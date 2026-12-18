"""storage/spool.py ——降级落盘：事件写入抛 OSError 时的暂存 spool。

我是：降级写路径的唯一落盘点——渠道（adapters）摄取事件时，事件写入抛
OSError（磁盘满/掉盘）就改投本模块，"收到 = 已写盘"的摄取语义在降级态下不破。
我不是：事件真值源（真值源是 PostgreSQL），也不理解事件语义——只负责把事件行
按日期落进 spool/YYYY-MM-DD.jsonl，并在启动时按序交还给回灌。

行格式：``content_hash`` 以 ``compute_content_hash`` 填充，整行由
``event_to_json`` 序列化；spool 无哈希链，``prev_hash`` 不写。读回（iter_spool）
经 ``event_from_json`` 前向容忍面。

append-only：只以 "a" 追加模式打开分片，无 truncate/rewrite 代码路径；落盘
失败（spool 目录被文件占据、磁盘整体不可用）原样上抛不吞——"spool 也失败才
上抛"，宁可报错不可静默。spool 不进备份集（瞬态降级物，回灌即完成使命；备份
反而引入重复回灌风险）。回灌不自动删源文件，运维确认后手动清理；重复回灌由
事件库对 event_id 与 content_hash 的唯一约束拦截（DuplicateEventError）。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from loguru import logger

from src.events import Event, compute_content_hash, event_from_json, event_to_json

# 数据根下的 spool 目录名
SPOOL_DIR = "spool"


def _day_of(ts: str):
    """事件归属日 = ts 字符串自带的日历日。"""
    return datetime.fromisoformat(ts).date()


def _spool_dir(root: Path) -> Path:
    return Path(root) / SPOOL_DIR


async def spool_append(root: Path, event: Event) -> None:
    """降级追加一个事件到其归属日分片（接口契约）。

    content_hash 在此填充（先于序列化）；行 = 单行 write + "\\n" + flush + fsync
    （降级物是此刻唯一着落，必须持久）。
    目录创建/打开/写盘任一失败 → OSError 原样上抛不吞（spool 也失败
    才上抛给渠道面，宁可报错不可静默旁落）。
    """
    event.content_hash = compute_content_hash(event)
    day = _day_of(event.ts)
    directory = _spool_dir(root)
    directory.mkdir(parents=True, exist_ok=True)  # 目录被文件占据 → FileExistsError 上抛
    with open(directory / f"{day.isoformat()}.jsonl", "a", encoding="utf-8") as f:
        f.write(event_to_json(event) + "\n")  # 单行 write + \n（行级原子性）
        f.flush()
        os.fsync(f.fileno())


def iter_spool(root: Path) -> Iterator[Event]:
    """启动回灌扫描：文件名升序逐文件、文件内逐行产出事件（接口契约）。

    spool 目录不存在 / 目录为空 → 空迭代不炸（启动编排每次都要扫，缺席是常态）。
    损坏行（崩溃残留半行等解析失败形态）跳过并写 app 日志——spool 是降级物，
    不可解析的内容无法回灌，静默丢弃不可接受、fail-fast 会把启动变成永久死锁
    （spool 不自动删），折中为留痕跳过（行内容进日志供人工捞回）。
    """
    directory = _spool_dir(root)
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.jsonl")):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    yield event_from_json(line)
                except (ValueError, KeyError) as exc:
                    logger.warning(
                        "spool 回灌扫描跳过损坏行（{}）：{}", exc, line[:160]
                    )


def spool_is_empty(root: Path) -> bool:
    """spool 是否为空（启动编排"非空才回灌"的判据面）。

    无目录 / 目录内分片均无事件行 → True；任一分片有非空行 → False。
    """
    directory = _spool_dir(root)
    if not directory.is_dir():
        return True
    for path in sorted(directory.glob("*.jsonl")):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    return False
    return True
