"""brand/store.py —— 聊天头像与品牌名的持久化存储。

我是：``<data_root>/brand/`` 的唯一读写面——``brand.json``（AI 名、用户名、
应用名与头像版本）+ ``<名字>-头像.png``（AI / 用户聊天头像）。我不是：
HTTP 路由（归 WebAdapter）、资源清单缓存（归 companion/resource_manifest）或
客户端状态；调用方只通过本模块读写文件。

brand.json 由装配层按独立名称记录（``src.brand.names.read_names``）生成，带
``managed: true`` 标记；若运维手工放置了不带该标记的 brand.json，则保留其
其他字段（如 app_title），名字仍跟随记录。头像上传必须是 PNG，写盘走同目录
临时文件 + 原子替换，避免半截文件被客户端读到。初始头像模板位于
``defaults_dir``（仓库 ``configs/brand.example/``），缺头像时只复制不覆盖；
运行时改名/上传/删除都只影响数据目录，不回写模板。改名时自定义头像随角色
迁移（见 ``ensure``）。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Mapping
from urllib.parse import quote

from loguru import logger

# 同进程内串行化 BrandStore 的文件可变操作（ensure/save_avatar/delete_avatar）。
# HTTP 处理器经 asyncio.to_thread 在独立工作线程调用，没有这把锁时两个并发
# 请求会各自无锁地读 brand.json、改名头像、再写 brand.json，互相踩踏。
# 必须可重入（RLock）：save_avatar/delete_avatar 把 ensure() 调用也纳入同一把
# 锁的持有范围内（ensure 自身也会获取这把锁），否则就还是「先无锁 ensure、
# 再加锁用其结果」的旧模式，中间有并发改名的 TOCTOU 窗口。
_FILE_LOCK = threading.RLock()

BRAND_FILENAME = "brand.json"
AVATAR_ROLES = ("ai", "user")
MAX_AVATAR_BYTES = 8 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_AI_NAME = "zero"
DEFAULT_USER_NAME = "用户"
# 跟踪的初始头像模板（只读）；运行时头像永远写入品牌目录，不回写仓库。
DEFAULT_AVATAR_FILES = {"ai": f"{DEFAULT_AI_NAME}-头像.png", "user": f"{DEFAULT_USER_NAME}-头像.png"}


class BrandValidationError(ValueError):
    """头像上传校验失败（HTTP 面映射为 400/413）。"""


def _atomic_write(path: Path, payload: bytes) -> None:
    """同目录临时文件 + fsync + os.replace；失败清理临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


class BrandStore:
    """brand 目录读写面（目录不存在时自动创建）。"""

    def __init__(self, root: Path, defaults_dir: Path | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # 初始头像模板目录（configs/brand.example，随代码发布）；None = 不播种。
        self.defaults_dir = Path(defaults_dir) if defaults_dir is not None else None

    # ------------------------------------------------------------- brand.json

    def _read(self) -> dict:
        path = self.root / BRAND_FILENAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("brand.json 读取失败（按缺席处理）：{}：{!r}", path, exc)
            return {}
        return raw if isinstance(raw, dict) else {}

    def _write(self, config: dict) -> None:
        payload = (
            json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        _atomic_write(self.root / BRAND_FILENAME, payload)

    @staticmethod
    def _defaults(defaults: Mapping[str, str]) -> dict:
        ai_name = str(defaults.get("ai_name") or DEFAULT_AI_NAME)
        user_name = str(defaults.get("user_name") or DEFAULT_USER_NAME)
        app_title = str(defaults.get("app_title") or ai_name)
        return {
            "ai_name": ai_name,
            "user_name": user_name,
            "app_title": app_title,
            "managed": True,
            "ai_avatar_version": "",
            "user_avatar_version": "",
            "ai_avatar_custom": False,
            "user_avatar_custom": False,
        }

    def ensure(self, defaults: Mapping[str, str]) -> dict:
        """确保 brand.json 在场并返回有效配置。

        - 文件缺席：按 defaults（即名称记录）生成 managed 配置；
        - managed 配置：名字始终随 defaults 更新（app_title 跟随 ai_name），
          保留未知键与头像版本；
        - 人工配置（无 managed）：名字同样始终随 defaults 更新，但保留其他
          字段（如 app_title）不被覆盖；
        - 名字变化时按角色把旧头像文件改名到新名字（见 ``_migrate_avatar_names``），
          custom 标记随文件迁移；
        - 两个角色仍缺头像时从 defaults_dir 播种初始头像（只补缺、绝不覆盖
          运行期上传的自定义头像，也不回写仓库模板）。
        """
        with _FILE_LOCK:
            current = self._read()
            if not current:
                effective = self._defaults(defaults)
            elif current.get("managed") is True:
                effective = dict(current)
                ai_name = str(defaults.get("ai_name") or DEFAULT_AI_NAME)
                effective["ai_name"] = ai_name
                effective["user_name"] = str(defaults.get("user_name") or DEFAULT_USER_NAME)
                effective["app_title"] = str(defaults.get("app_title") or ai_name)
                effective.setdefault("ai_avatar_version", "")
                effective.setdefault("user_avatar_version", "")
            else:
                effective = dict(current)
                effective["ai_name"] = str(defaults.get("ai_name") or DEFAULT_AI_NAME)
                effective["user_name"] = str(defaults.get("user_name") or DEFAULT_USER_NAME)
                effective.setdefault("app_title", effective["ai_name"])
                effective.setdefault("ai_avatar_version", "")
                effective.setdefault("user_avatar_version", "")
            for role in AVATAR_ROLES:
                # 手放的 brand.json 没有 custom 标记：按未上传自定义头像处理。
                effective.setdefault(f"{role}_avatar_custom", False)
            self._migrate_avatar_names(current, effective)
            self._refresh_avatar_fields(effective)
            if effective != current:
                self._write(effective)
            return effective

    def _migrate_avatar_names(self, previous: Mapping, effective: Mapping) -> None:
        """名字变化时把 ``<旧名>-头像.png`` 改名为 ``<新名>-头像.png``。

        两阶段搬运：先算出两个角色各自的旧->新映射，把需要搬运的源文件都挪到
        同目录下唯一的临时名，再把临时文件逐个落到各自的最终名。这样即使
        AI 改名到用户当前名、用户同时改名离开（互换/链式改名），每个角色的
        目标路径在挪动阶段都不会被「本次调用将要搬走的另一文件」占住。
        临时阶段完成后，若某个最终目标被不属于本次搬运集合的文件占用（无关
        文件），把对应临时文件挪回旧名并记警告，不覆盖、不丢弃该文件。
        符号链接一律跳过；custom 标记随文件搬运（由 _refresh_avatar_fields 读取
        搬运后的文件状态）。旧名/新名解析失败（含非法文件名字符）时跳过该角色。
        """
        if not previous:
            return
        pending = []  # [(role, old_name, new_name, old_path, new_path)]
        for role in AVATAR_ROLES:
            key = "ai_name" if role == "ai" else "user_name"
            old_name = previous.get(key)
            new_name = effective.get(key)
            if not old_name or not new_name or old_name == new_name:
                continue
            old_path = self.avatar_path(role, {"ai_name": old_name, "user_name": old_name})
            new_path = self.avatar_path(role, {"ai_name": new_name, "user_name": new_name})
            if old_path is None or new_path is None:
                continue
            if not old_path.is_file() or old_path.is_symlink():
                continue
            pending.append((role, old_name, new_name, old_path, new_path))
        if not pending:
            return

        moved_to_temp = []  # [(role, old_name, new_name, temp_path, new_path)]
        for role, old_name, new_name, old_path, new_path in pending:
            temp_path = old_path.with_name(f".{old_path.name}.{uuid.uuid4().hex}.tmp")
            try:
                os.replace(old_path, temp_path)
            except OSError as exc:
                logger.warning("头像改名失败（名字变化：{} -> {}，角色 {}，移至临时名）：{!r}",
                               old_name, new_name, role, exc)
                continue
            moved_to_temp.append((role, old_name, new_name, temp_path, new_path))

        for role, old_name, new_name, temp_path, new_path in moved_to_temp:
            if new_path.exists() or new_path.is_symlink():
                # 目标被本次搬运集合以外的文件占用：挪回旧名，不覆盖、不丢弃。
                old_path = self.avatar_path(role, {"ai_name": old_name, "user_name": old_name})
                try:
                    os.replace(temp_path, old_path)
                except OSError as exc:
                    logger.warning(
                        "头像改名失败（名字变化：{} -> {}，角色 {}，目标被占用且无法挪回旧名）：{!r}",
                        old_name, new_name, role, exc,
                    )
                else:
                    logger.warning(
                        "头像改名跳过（名字变化：{} -> {}，角色 {}，目标已被无关文件占用，已挪回旧名）",
                        old_name, new_name, role,
                    )
                continue
            try:
                os.replace(temp_path, new_path)
            except OSError as exc:
                logger.warning("头像改名失败（名字变化：{} -> {}，角色 {}，落至新名）：{!r}",
                               old_name, new_name, role, exc)

    # --------------------------------------------------------------- 头像面

    @staticmethod
    def _role_name(role: str, config: Mapping) -> str:
        if role == "ai":
            return str(config.get("ai_name") or DEFAULT_AI_NAME)
        if role == "user":
            return str(config.get("user_name") or DEFAULT_USER_NAME)
        raise BrandValidationError(f"未知头像角色：{role!r}")

    @staticmethod
    def _safe_stem(name: str) -> str:
        """头像文件名只接受单段名字；拒绝路径分隔符/空名防止写盘逃逸。"""
        value = str(name or "").strip()
        if not value or value in (".", ".."):
            return ""
        if any(char in value for char in ("/", "\\", "\x00")):
            return ""
        return value

    def avatar_path(self, role: str, config: Mapping) -> Path | None:
        stem = self._safe_stem(self._role_name(role, config))
        return self.root / f"{stem}-头像.png" if stem else None

    def _seed_default_avatar(self, role: str, config: Mapping) -> bool:
        """从模板复制初始头像（只补缺；模板/目标异常一律安全跳过）。"""
        if self.defaults_dir is None:
            return False
        template = self.defaults_dir / DEFAULT_AVATAR_FILES[role]
        target = self.avatar_path(role, config)
        if target is None or not template.is_file() or template.is_symlink():
            return False
        if target.exists() or target.is_symlink():
            return False
        try:
            _atomic_write(target, template.read_bytes())
            return True
        except OSError as exc:
            logger.warning("初始头像播种失败（保持缺席）：{}：{!r}", target, exc)
            return False

    def _refresh_avatar_fields(self, config: dict) -> None:
        """补齐/刷新头像版本、公开 URL 与 custom 标记（缺席 = 空值）。"""
        for role in AVATAR_ROLES:
            seeded = self._seed_default_avatar(role, config)
            version = self.avatar_version(role, config) if self.has_avatar(role, config) else ""
            config[f"{role}_avatar_version"] = version
            config[f"{role}_avatar_url"] = self.avatar_url(role, config) if version else ""
            if seeded or not version:
                # 播种/缺席 = 初始默认头像，不算用户自定义头像。
                config[f"{role}_avatar_custom"] = False

    def avatar_url(self, role: str, config: Mapping) -> str:
        """后端签发的相对头像 URL（含版本查询串；缺席 = 空串）。"""
        if not self.has_avatar(role, config):
            return ""
        stem = self._safe_stem(self._role_name(role, config))
        if not stem:
            return ""
        path = f"/{quote(stem, safe='')}-头像.png"
        version = self.avatar_version(role, config)
        return f"{path}?v={quote(version, safe='')}" if version else path

    def has_avatar(self, role: str, config: Mapping) -> bool:
        path = self.avatar_path(role, config)
        return path is not None and path.is_file() and not path.is_symlink()

    def avatar_version(self, role: str, config: Mapping) -> str:
        path = self.avatar_path(role, config)
        if path is None:
            return ""
        try:
            stat = path.stat()
        except OSError:
            return ""
        return f"{stat.st_mtime_ns:x}-{stat.st_size:x}"

    def _prune_avatars(self, config: Mapping) -> None:
        """只保留当前 AI / 用户两个头像文件；名字变化后的旧文件不再投递。"""
        keep = {
            path.resolve()
            for role in AVATAR_ROLES
            if (path := self.avatar_path(role, config)) is not None
        }
        for candidate in self.root.glob("*-头像.png"):
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                if candidate.resolve() not in keep:
                    candidate.unlink()
            except OSError:
                continue

    def save_avatar(self, role: str, data: bytes, defaults: Mapping[str, str]) -> dict:
        """校验并原子写入头像，返回更新后的配置（含版本）。"""
        if role not in AVATAR_ROLES:
            raise BrandValidationError(f"未知头像角色：{role!r}")
        if not data:
            raise BrandValidationError("头像文件为空")
        if len(data) > MAX_AVATAR_BYTES:
            raise BrandValidationError(
                f"头像文件不能超过 {MAX_AVATAR_BYTES // (1024 * 1024)} MB"
            )
        if not data.startswith(_PNG_SIGNATURE):
            raise BrandValidationError("头像必须是 PNG 图片")
        # ensure() 本身会重入同一把 RLock；与后续改名/取路径同锁，杜绝「先无锁
        # ensure、再加锁用其结果」之间的改名竞态（并发改名可能让 config 过期）。
        with _FILE_LOCK:
            config = self.ensure(defaults)
            target = self.avatar_path(role, config)
            if target is None:
                raise BrandValidationError("显示名包含不能用于头像文件名的字符")
            self._prune_avatars(config)
            _atomic_write(target, data)
            config[f"{role}_avatar_version"] = self.avatar_version(role, config)
            config[f"{role}_avatar_url"] = self.avatar_url(role, config)
            config[f"{role}_avatar_custom"] = True
            self._write(config)
            return config

    def delete_avatar(self, role: str, defaults: Mapping[str, str]) -> dict:
        """删除当前自定义头像并恢复初始头像；文件缺席视为幂等成功。"""
        if role not in AVATAR_ROLES:
            raise BrandValidationError(f"未知头像角色：{role!r}")
        # 同上：ensure() 与随后的删除/刷新同锁持有，避免中间被并发改名插入。
        with _FILE_LOCK:
            config = self.ensure(defaults)
            target = self.avatar_path(role, config)
            if target is not None:
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
            config[f"{role}_avatar_custom"] = False
            self._refresh_avatar_fields(config)
            self._write(config)
            return config

    # ----------------------------------------------------------- 公开静态面

    def public_file(self, rel: str) -> Path | None:
        """只暴露 brand.json 与顶层 ``*-头像.png``，拒绝子路径/隐藏文件。"""
        name = str(rel or "")
        if not name or "/" in name or "\\" in name or name != Path(name).name or name.startswith("."):
            return None
        if name != BRAND_FILENAME and not name.endswith("-头像.png"):
            return None
        target = self.root / name
        try:
            resolved = target.resolve()
            if resolved.parent != self.root.resolve():
                return None
            if target.is_symlink() or not resolved.is_file():
                return None
            return resolved
        except OSError:
            return None

    def contains(self, path: Path) -> bool:
        """路径是否位于品牌目录内（静态响应据此加 no-cache）。"""
        try:
            Path(path).resolve().relative_to(self.root.resolve())
            return True
        except (OSError, ValueError):
            return False
