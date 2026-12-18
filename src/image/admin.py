"""image/admin.py ——生图配置热更面（装配面后半）。

v1 零端点零设置页：热更不走管理桥写面，而是装配根周期调用
ImageConfigWatcher.poll()——对 config_sources.image 实际选择的现存文件取指纹
（层/路径/mtime_ns/大小），指纹变化即重装载 + 重建客户端，经 on_swap 回调
原子换入换出（装配根把回调接到 tools/imagegen 的 activate/deactivate：客户端
在场 → image_gen 注册/换入；None → image_gen 注销）。

边界：只观测配置文件；密钥环境变量运行中变更不触发（进程环境本就不热更，
.env 改动需重启——speech 管理桥之外的既有口径）。重载失败 = None（声明式
缺席，零炸），日志点名原因、零密钥。

我是：配置文件指纹比对 + 换入调度。我不是：配置解析/客户端构造（providers）、
工具注册（tools/imagegen）、配置写面（v1 无写面， 零新增写点）。
"""

from __future__ import annotations

from typing import Callable

from loguru import logger

from src.image import providers as _providers

# 装配根轮询间隔（秒）：覆盖层改写后数秒内生效
POLL_INTERVAL_S = 5.0


def _fingerprint() -> tuple:
    try:
        consumed = _providers.sources().consumed()
    except Exception as exc:  # noqa: BLE001 — 定位失败视作「全层缺席」指纹
        logger.debug("image 配置定位失败（按缺席处理）：{!r}", exc)
        return ()
    out = []
    for layer, path in consumed:
        try:
            st = path.stat()
        except OSError:
            continue
        out.append((layer, str(path), st.st_mtime_ns, st.st_size))
    return tuple(out)


class ImageConfigWatcher:
    """配置指纹热更器：reload() 无条件重建并换入；poll() 指纹变化才 reload。"""

    def __init__(self, on_swap: Callable[[object], None], *,
                 builder: Callable[[], object] | None = None,
                 fingerprint: Callable[[], tuple] | None = None) -> None:
        self._on_swap = on_swap
        self._builder = builder or _providers.build_from_disk
        self._fingerprint = fingerprint or _fingerprint
        self._last: tuple | None = None
        self.client = None

    def reload(self) -> object:
        self._last = self._fingerprint()
        try:
            client = self._builder()
        except Exception as exc:  # noqa: BLE001 — 构造面失败 = 声明式缺席
            logger.warning("image 客户端重建失败（降级缺席）：{!r}", exc)
            client = None
        previous, self.client = self.client, client
        self._on_swap(client)
        if previous is not client:
            logger.info("image 客户端热更换入：{} → {}",
                        "在场" if previous is not None else "缺席",
                        "在场" if client is not None else "缺席")
        return client

    def poll(self) -> bool:
        """指纹变化 → reload 并返回 True；未变 → False（零 I/O 之外零副作用）。"""
        current = self._fingerprint()
        if self._last is not None and current == self._last:
            return False
        self.reload()
        return True
