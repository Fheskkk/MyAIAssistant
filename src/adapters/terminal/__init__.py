"""adapters/terminal/ ——终端感官：stdin 读入 → 先落盘 → 后入队；stdout 流式渲染。

 我是：感官（纯生产者）——把用户键入的事实
写进档案并投进信箱，把认知环的流式产出打到终端。我不是：认知（kernel）、
也不读档案（arch ：运行时对事件流只写不读；读归启动恢复/投影重建）。

先落盘后入队（顺序不可反，arch）：用户输入 append 进
T0 的那一刻起就是事实——崩在两步之间事件已躺在档案里，重启捞得回来；
反过来处理完没落盘，状态真丢。 落盘含降级半边：主日志写失败 →
spool 暂存（防线②）+ 降级提示（degraded ack），入队照常。

session 生命周期声明：会话在 __init__
建立，session_started（channel="terminal"）随首条用户输入落账——恒先于该
会话任何 message 落盘，session_id 与后续消息同一来源；落盘不入箱（
声明不是认知输入，delivery 留痕先例同口径），EOF 零输入会话零声明。

stdin 读取：自管 daemon 线程阻塞 readline——事件循环
真挂起零 CPU（信箱模型 睡眠的机制基础，不轮询不 select），读到的行经
call_soon_threadsafe 投递回环内桥接队列（线程侧只 put_nowait，回调 FIFO 保序）。
不用 asyncio.to_thread：线程池线程会被 asyncio.run 收尾 shutdown_default_executor
join，Ctrl-C 后进程要等真实 stdin 的下一次回车才退（review 缺陷）；
daemon 线程不阻塞解释器退出——停机立即，被取消后仍阻塞在 readline 上的读取
线程随进程消亡。EOF（readline 返回空串）结束本感官；空行跳过不落账。
读取线程的 RuntimeError（事件循环已关）与 OSError/ValueError（stdin 已拆）是
停机竞态的正常形态，静默退场不落日志（避免停机时触碰正在拆卸的日志 sink）。

render（契约）：stdout 流式打印 delta；delta=None 为合法形态（纯
工具调用占位），直接 noop。
"""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

from src.events import new_event, new_session_id
from src.storage.spool import spool_append


class TerminalAdapter:
    """终端感官（run(storage, queue) 读入→落盘→入队；render(chunk) 打印）。"""

    def __init__(self, session_id: str | None = None) -> None:
        # 终端会话：一个进程一个 ses_（渠道维度，跨轮共享历史）
        self._session_id = session_id or new_session_id()
        self._reader: threading.Thread | None = None
        # session_started 落账守卫：声明事件在
        # run 读循环内、首条用户输入落盘前落 T0（幂等守卫，一实例一次；EOF
        # 零输入零声明）——会话身份在 __init__ 生成，落账时点惰性。
        self._started_declared = False

    def _read_stdin(self, loop: asyncio.AbstractEventLoop, bridge: asyncio.Queue) -> None:
        """daemon 线程体：阻塞 readline → call_soon_threadsafe 投递桥接队列。

        线程侧不做任何落账/入队决策（的 append/put 只存在于 run() 内），
        只把原始行原样送回事件循环——顺序语义与"零 CPU 挂起"由此共存。
        """
        try:
            while True:
                line = sys.stdin.readline()
                loop.call_soon_threadsafe(bridge.put_nowait, line)
                if line == "":
                    return  # EOF：读取线程退场，EOF 标记由 run() 消费
        except (RuntimeError, OSError, ValueError):
            return  # 循环已关 / stdin 已拆：停机竞态，静默退场（daemon 不阻塞退出）

    async def _declare_session_started(self, storage) -> None:
        """session_started 落账：会话于
        __init__ 建立，声明随**首条用户输入**落 T0（恒先于该会话任何 message
        落盘，session_id 同一 self._session_id）。惰性时点定策：EOF 零输入
        会话不该留下空壳 started。落盘不入箱（同款：生命周期声明不是认知输入，delivery
        留痕先例同口径；终端台账冻结面 = 每行输入恰一 put）；主日志写失败走
        spool 降级（防线②同款口径，spool 也失败原样上抛——数据神圣）。"""
        if self._started_declared:
            return
        event = new_event("session_started", self._session_id, channel="terminal")
        try:
            await storage.append(event)
        except OSError:
            root = getattr(storage, "root", None)
            if root is None:
                raise
            await spool_append(Path(root), event)
        self._started_declared = True

    async def run(self, storage, queue) -> None:
        """stdin 读入 → ①append 先落盘 → ②queue.put 后入队（顺序不可反）。

        降级分支（防线②）：主日志 append 抛 OSError（磁盘满/
        掉盘）→ 事件改投 spool 落盘（仍先于入队， 扩展口径"先落盘（含
        spool）后入队"）+ stdout 打印降级提示（渠道侧可区分两态）+ 事件照常入队
        （degraded ack：认知环消费面不停摆）。spool 也失败 → OSError 原样上抛
        （数据神圣：宁可报错不可静默，停机归监督面）。
        """
        loop = asyncio.get_running_loop()
        bridge: asyncio.Queue = asyncio.Queue()  # 无界桥（线程侧 put_nowait 不会背压）
        self._reader = threading.Thread(
            target=self._read_stdin,
            args=(loop, bridge),
            name="terminal-stdin-reader",
            daemon=True, # 停机关键：解释器退出不 join 它（review）
        )
        self._reader.start()
        while True:
            line = await bridge.get()
            if line == "":
                return  # EOF：stdin 关闭，感官退场（信箱与认知环不受影响）
            text = line.rstrip("\n")
            if not text:
                continue  # 空行不是用户事实，不落账
            await self._declare_session_started(storage) # 首条输入前声明（幂等）
            event = new_event(
                "message",
                self._session_id,
                role="user",
                content=text,
                channel="terminal",
            )
            try:
                await storage.append(event) # ① 先落盘（此后该输入已是事实）
            except OSError:
                # 降级落盘（防线②）：主日志不可写 ≠ 消息无着落——spool 暂存，
                # 下次启动回灌（存储面没有 root 时无法降级，原样上抛不静默）。
                root = getattr(storage, "root", None)
                if root is None:
                    raise
                await spool_append(Path(root), event)
                print("[degraded] 主日志写入失败，消息已降级保全至 spool"
                      "（恢复后自动回灌）", flush=True)
            await queue.put(event)       # ② 后入队（认知环消费；正常/降级同路）

    def render(self, chunk) -> None:
        """流式渲染：逐 chunk 打印 delta（flush 保终端实时感；None/空 delta noop）。"""
        delta = getattr(chunk, "delta", None)
        if not delta:
            return
        print(delta, end="", flush=True)
