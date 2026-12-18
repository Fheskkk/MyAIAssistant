"""Read exact allowed original evidence (diary snapshots and T0 events) for soul refinement."""
from src.storage import governance as durable
from src.storage.reader import iter_events
from src.storage.diary_source import read_diary_snapshot


def read_source(root, ref):
    if not isinstance(ref, dict):
        raise ValueError('invalid_source')
    if ref.get('kind') == 'diary':
        if ref.get('coordinate_system') != 'utf8-surrogateescape-char-v1':
            raise ValueError('invalid_source')
        result = read_diary_snapshot(root, source_path=ref['source_path'], source_version=ref['source_version'])
        if result['state'] != 'available':
            raise durable.StateUnreadable('restricted_source' if result['state'] == 'restricted' else 'missing_snapshot')
        text = result['raw_bytes'].decode('utf-8', 'surrogateescape')
        start, end = ref.get('source_start'), ref.get('source_end')
    elif ref.get('kind') == 'event':
        blocked = durable.read_state(root, 'source_restrictions').get('event_ids', [])
        if not isinstance(blocked, list):
            raise durable.StateUnreadable('state_unreadable')
        if ref.get('event_id') in blocked:
            raise durable.StateUnreadable('restricted_source')
        event = next((ev for ev in iter_events(root) if ev.event_id == ref.get('event_id')), None)
        if event is None:
            raise durable.StateUnreadable('missing_snapshot')
        if event.type not in ('message', 'tool_result') or (event.type == 'tool_result' and event.payload.get('ok') is not True):
            raise ValueError('invalid_source')
        text = event.payload.get('content', event.payload.get('result', ''))
        if not isinstance(text, str):
            raise ValueError('invalid_source')
        start, end = ref.get('start', 0), ref.get('end', len(text))
        if ('start' in ref) != ('end' in ref):
            raise ValueError('invalid_source')
    else:
        raise ValueError('invalid_source')
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
        raise ValueError('invalid_source')
    return text[start:end]
