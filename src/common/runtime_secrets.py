"""客户端管理的运行时 Provider 密钥（secrets.local.yaml）。

生命周期与 .env 分离：.env 只承载管理员启动配置；本模块是 LLM/语音客户端
新增或更换 Key 的唯一运行时落点。文件按命名空间分组，只保存非空单行字符串。

本模块不记录密钥值，也不修改 os.environ。写盘经 config_io.atomic_write_text
（同目录临时文件 + fsync + replace，新文件 0600）；线程锁与 POSIX flock 保护
同一主机上的并发读改写。Windows 无 fcntl 时退化为进程内锁（桌面单进程场景）。
"""

from __future__ import annotations

import contextlib
import os
import re
import threading
from pathlib import Path
from typing import Mapping

import yaml

from src.common import config_io

NAMESPACES = frozenset({"providers", "speech", "image"})
_NAME_RE = re.compile(r"^[a-z0-9_]+$")
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_RUNTIME_PREFIX = "runtime:"

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.RLock] = {}
try:  # POSIX 生产部署：跨进程互斥；Windows 仅进程内锁。
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows 开发环境
    _fcntl = None


class SecretReferenceError(ValueError):
    """引用形态、命名空间、名称或密钥值非法（消息不含真实值）。"""


class SecretStoreError(RuntimeError):
    """密钥文件不可读、损坏或结构非法（消息不含文件内容/真实值）。"""


def parse_reference(reference: object) -> tuple[str, str]:
    """runtime:<namespace>/<name> → (namespace, name)；非法输入不回显原文。"""
    text = str(reference or "").strip()
    if not text.startswith(_RUNTIME_PREFIX):
        raise SecretReferenceError("运行时密钥引用必须以 runtime: 开头")
    body = text[len(_RUNTIME_PREFIX):]
    namespace, sep, name = body.partition("/")
    if not sep or namespace not in NAMESPACES:
        raise SecretReferenceError("运行时密钥引用的命名空间不受支持")
    if not name or "/" in name or not _NAME_RE.fullmatch(name):
        raise SecretReferenceError("运行时密钥名称非法")
    return namespace, name


def reference(namespace: str, name: str) -> str:
    if namespace not in NAMESPACES or not _NAME_RE.fullmatch(name):
        raise SecretReferenceError("运行时密钥命名空间或名称非法")
    return f"{_RUNTIME_PREFIX}{namespace}/{name}"


def validate_secret(value: object) -> str:
    if not isinstance(value, str) or not value or "\r" in value or "\n" in value:
        raise SecretReferenceError("api_key 须为非空单行字符串")
    return value


def api_key_ref(entry: Mapping) -> str:
    """返回条目的运行时引用；只有 api_key（${ENV_VAR} 或字面值）的条目返回空串。
    api_key 与 api_key_ref 同时存在直接拒绝。"""
    plain = str(entry.get("api_key") or "").strip()
    runtime = str(entry.get("api_key_ref") or "").strip()
    if plain and runtime:
        raise SecretReferenceError("api_key 与 api_key_ref 互斥，不能同时设置")
    if runtime:
        parse_reference(runtime)
    return runtime


def _path_lock(path: Path) -> threading.RLock:
    key = path.resolve(strict=False)
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _file_lock(path: Path):
    """同一密钥文件的进程内/跨进程写锁；锁文件本身不含秘密。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    with _path_lock(path):
        with lock_path.open("a+b") as handle:
            if os.name == "posix":
                os.chmod(lock_path, 0o600)
            if _fcntl is not None:
                _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX)
            try:
                yield
            finally:
                if _fcntl is not None:
                    _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)


class RuntimeSecretStore:
    """一个 secrets.local.yaml 的受限读写面；每次操作重新读盘，支持重启/多进程。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _read_doc(self) -> dict:
        if not self.path.is_file():
            return {}
        try:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            raise SecretStoreError("运行时密钥文件不可读或不是合法 YAML") from None
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise SecretStoreError("运行时密钥文件顶层必须是映射")
        doc: dict[str, dict[str, str]] = {}
        for namespace, rows in raw.items():
            if namespace not in NAMESPACES:
                raise SecretStoreError("运行时密钥文件包含未知命名空间")
            if rows is None:
                rows = {}
            if not isinstance(rows, dict):
                raise SecretStoreError("运行时密钥命名空间必须是映射")
            values: dict[str, str] = {}
            for name, value in rows.items():
                if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
                    raise SecretStoreError("运行时密钥文件包含非法名称")
                if not isinstance(value, str) or not value or "\r" in value or "\n" in value:
                    raise SecretStoreError("运行时密钥文件包含非法密钥值")
                values[name] = value
            doc[namespace] = values
        return doc

    def get(self, ref: str) -> str | None:
        namespace, name = parse_reference(ref)
        with _path_lock(self.path):
            return self._read_doc().get(namespace, {}).get(name)

    def set(self, namespace: str, name: str, value: str) -> str:
        ref = reference(namespace, name)
        secret = validate_secret(value)
        with _file_lock(self.path):
            doc = self._read_doc()
            doc.setdefault(namespace, {})[name] = secret
            self._write_doc(doc)
        return ref

    def delete(self, namespace: str, name: str) -> bool:
        parse_reference(reference(namespace, name))
        with _file_lock(self.path):
            doc = self._read_doc()
            rows = doc.get(namespace)
            if not rows or name not in rows:
                return False
            rows.pop(name)
            if not rows:
                doc.pop(namespace, None)
            self._write_doc(doc)
        return True

    def _write_doc(self, doc: dict) -> None:
        # safe_dump 只包含已校验键值；排序使文件稳定且不保留任何未知字段。
        text = yaml.safe_dump(doc, allow_unicode=False, sort_keys=True,
                              default_flow_style=False)
        config_io.atomic_write_text(self.path, text, 0o600)


def display_api_key_ref(entry: Mapping) -> str | None:
    """管理视图只回显合法 runtime 引用；非法值（可能被误填成明文）一律省略。"""
    try:
        return api_key_ref(entry) or None
    except SecretReferenceError:
        return None


def resolve_api_key(entry: Mapping, *, provider: str, environ: Mapping[str, str],
                    store: RuntimeSecretStore, error_type=RuntimeError) -> str:
    """统一展开 api_key ${ENV_VAR} 或 api_key_ref runtime:。

    字面 api_key 用于本地端点/手工配置。任何引用缺失或存储损坏均抛
    error_type，错误只含 provider、变量名或运行时引用，不含值。
    """
    if not isinstance(entry, Mapping):
        raise error_type(f"provider {provider!r} 的配置条目必须是映射")
    try:
        api_key_ref(entry)
    except SecretReferenceError as exc:
        raise error_type(f"provider {provider!r} 的 api_key 引用非法：{exc}") from None
    runtime = api_key_ref(entry)
    raw_ref = runtime or entry.get("api_key") or ""
    return resolve_key_reference(
        raw_ref, provider=provider, environ=environ, store=store,
        error_type=error_type)


def resolve_key_reference(raw_ref: object, *, provider: str,
                          environ: Mapping[str, str], store: RuntimeSecretStore,
                          error_type=RuntimeError) -> str:
    """展开已提取的 `${ENV_VAR}`、`runtime:` 或字面 Key。"""
    original = str(raw_ref or "")
    key = original.strip()
    if key.startswith("runtime:"):
        try:
            parse_reference(key)
            value = store.get(key)
        except SecretReferenceError:
            raise error_type(
                f"provider {provider!r} 的 api_key_ref 非法"
            ) from None
        except SecretStoreError:
            raise error_type(
                f"provider {provider!r} 的运行时密钥存储不可用（引用 {key}）"
            ) from None
        if not value:
            raise error_type(
                f"provider {provider!r} 的 api_key_ref {key} 未设置"
            )
        return value
    match = _ENV_REF_RE.fullmatch(key.strip())
    if match is None:
        return original
    name = match.group(1)
    value = environ.get(name)
    if not value:
        raise error_type(
            f"provider {provider!r} 的 api_key 引用环境变量 {name} 未设置"
        )
    return value
