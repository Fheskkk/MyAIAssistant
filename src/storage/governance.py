"""Durable domain state and descriptor-relative, no-symlink asset access.

Read functions never create files. Locks are nonblocking across processes and
async-compatible within one process; corrupt state is never an empty ledger.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid


class StateUnreadable(RuntimeError):
    pass


def digest(value: bytes | str) -> str:
    return hashlib.sha256(value.encode('utf-8') if isinstance(value, str) else value).hexdigest()


def identity(value) -> str:
    return digest(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')))


def relative_parts(value: str) -> list[str]:
    if not isinstance(value, str) or not value or '\\' in value or '\x00' in value:
        raise ValueError('invalid_target')
    parts = value.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError('invalid_target')
    return parts


@contextlib.contextmanager
def directory(root, parts=(), *, create=False):
    # Every component is opened relative to an already verified directory fd.
    path = Path(root).absolute()
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in (*path.parts[1:], *parts):
            if part in ('', '.', '..'):
                raise ValueError('invalid_target')
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def read_bytes(root, relative: str) -> bytes:
    parts = relative_parts(relative)
    with directory(root, parts[:-1]) as parent:
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise StateUnreadable('unsafe_asset')
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                return stream.read()
        finally:
            os.close(fd)


def write_bytes(root, relative: str, body: bytes) -> None:
    parts = relative_parts(relative)
    with directory(root, parts[:-1], create=True) as parent:
        try:
            info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                raise StateUnreadable('unsafe_asset')
        except FileNotFoundError:
            pass
        temp = '.pending-' + uuid.uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb', closefd=False) as stream:
                stream.write(body)
                stream.flush()
                os.fsync(fd)
            os.rename(temp, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(fd)
            try:
                os.unlink(temp, dir_fd=parent)
            except FileNotFoundError:
                pass


def read_state(root, name: str, default=None) -> dict:
    try:
        result = json.loads(read_bytes(root, 'state/' + name + '.json'))
        if not isinstance(result, dict) or result.get('schema_version') != 1:
            raise ValueError('invalid_schema')
        maps = {'soul_versions': ('operations', 'current'),
                'diary_versions': ('sources', 'transitions', 'assets')}
        for key in maps.get(name, ()):
            if key in result and not isinstance(result[key], dict):
                raise ValueError('invalid_schema')
        if name == 'soul_versions':
            for operation in result.get('operations', {}).values():
                if not isinstance(operation, dict) or operation.get('status') not in ('pending', 'completed', 'failed', 'conflict') or any(not isinstance(operation.get(k), dict) for k in ('before_bodies', 'after_bodies', 'before_versions', 'after_versions')):
                    raise ValueError('invalid_schema')
        return result
    except FileNotFoundError:
        return {'schema_version': 1} if default is None else default
    except (ValueError, OSError) as exc:
        raise StateUnreadable('state_unreadable') from exc


def write_state(root, name: str, state: dict) -> None:
    write_bytes(root, 'state/' + name + '.json', json.dumps(
        {**state, 'schema_version': 1}, ensure_ascii=True, sort_keys=True).encode())


@contextlib.contextmanager
def domain_lock(root, name: str):
    import fcntl
    with directory(root, ('state',), create=True) as parent:
        fd = os.open(name + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)


@contextlib.asynccontextmanager
async def async_domain_lock(root, name: str):
    # Never block the event loop while a different instance is awaiting its LLM.
    while True:
        manager = domain_lock(root, name)
        try:
            manager.__enter__()
            break
        except BlockingIOError:
            await asyncio.sleep(0.05)
    try:
        yield
    finally:
        manager.__exit__(None, None, None)


def stage(domain: str, name: str, **context):
    from src.common import crash_hook
    crash_hook._crash_hook(domain + '.' + name, domain=domain, stage=name, **context)
