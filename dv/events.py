"""事件流：进程内事件总线 + SSE 序列化（ADR-002 §5）。

设计要点
--------
- 事件 id 单调递增，进程内唯一；断线重连用 ``Last-Event-ID`` 从环形缓冲续传。
- 事件带归属：``caller`` 有值的事件只发给该 caller 的订阅者；``audience="all"``
  或 ``caller=None`` 的系统事件（窗口变化、gateway 健康）发给所有订阅者。
- 管理身份（scope ``admin``）能看全部事件。ADR-002 §5 待定项按此落地。
- 慢订阅者不阻塞发布者：队列满时丢最旧的，并累加 ``dropped`` 计数。
- 没有 WebSocket。SSE 就是 HTTP + text/event-stream。

用法
----
    bus = EventBus()
    sub = bus.subscribe(caller="hermes", last_event_id=42)
    bus.publish("shell.exit", {"job_id": "job_x", "exit_code": 0}, caller="hermes")
    for chunk in sse_stream(sub):
        ...  # 写入 HTTP 响应体
"""
from __future__ import annotations

import json
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterator

# 环形缓冲默认保留的事件数（断线续传窗口）
DEFAULT_RING = 2000
# 单个订阅者的队列上限（慢客户端丢旧事件，不拖垮 gateway）
SUB_QUEUE_MAX = 1000


@dataclass(frozen=True)
class Event:
    """一条事件。``id`` 由总线分配，客户端重连时原样回传。"""

    id: int
    name: str
    data: dict[str, Any] = field(default_factory=dict)
    caller: str | None = None
    audience: str = "caller"  # caller | all
    ts: float = 0.0

    def payload(self) -> dict[str, Any]:
        """SSE ``data:`` 的内容。保留 event/ts/caller，方便客户端不看 SSE 头也能分类。"""
        out: dict[str, Any] = dict(self.data)
        out.setdefault("event", self.name)
        out.setdefault("event_id", self.id)
        out.setdefault("ts", self.ts)
        if self.caller is not None:
            out.setdefault("caller", self.caller)
        return out


class Subscriber:
    """一个 SSE 连接的收件箱。"""

    __slots__ = ("caller", "admin", "q", "closed", "dropped", "created", "last_id")

    def __init__(self, caller: str | None, admin: bool = False, maxsize: int = SUB_QUEUE_MAX) -> None:
        self.caller = caller
        self.admin = admin
        self.q: queue.Queue[Event] = queue.Queue(maxsize=maxsize)
        self.closed = False
        self.dropped = 0
        self.created = time.time()
        self.last_id = 0

    # ---- 可见性 ----
    def can_see(self, ev: Event) -> bool:
        if self.admin or ev.audience == "all":
            return True
        return ev.caller is not None and ev.caller == self.caller

    # ---- 投递 ----
    def offer(self, ev: Event) -> None:
        if self.closed:
            return
        while True:
            try:
                self.q.put_nowait(ev)
                return
            except queue.Full:
                try:
                    self.q.get_nowait()  # 丢最旧的
                    self.dropped += 1
                except queue.Empty:  # pragma: no cover - 竞争窗口
                    pass

    def get(self, timeout: float) -> Event | None:
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self) -> None:
        self.closed = True


class EventBus:
    """线程安全的事件总线。进程级单例由 entry/http.py 持有。"""

    def __init__(self, ring_size: int = DEFAULT_RING) -> None:
        self._lock = threading.Lock()
        self._next = 1
        self._ring: deque[Event] = deque(maxlen=ring_size)
        self._subs: list[Subscriber] = []
        self._published = 0
        self._start = time.monotonic()

    # ---- 发布 ----
    def publish(
        self,
        name: str,
        data: dict[str, Any] | None = None,
        *,
        caller: str | None = None,
        audience: str = "caller",
    ) -> int:
        """发布一条事件，返回事件 id。发布路径绝不做 I/O。"""
        with self._lock:
            ev = Event(
                id=self._next,
                name=name,
                data=data or {},
                caller=caller,
                audience=audience,
                ts=time.time(),
            )
            self._next += 1
            self._published += 1
            self._ring.append(ev)
            for sub in self._subs:
                if sub.can_see(ev):
                    sub.offer(ev)
            return ev.id

    # ---- 订阅 ----
    def subscribe(
        self,
        caller: str | None,
        *,
        admin: bool = False,
        last_event_id: int | None = None,
    ) -> Subscriber:
        """注册订阅者；``last_event_id`` 命中的话先补发环形缓冲里的事件。"""
        sub = Subscriber(caller=caller, admin=admin)
        with self._lock:
            if last_event_id:
                for ev in self._ring:
                    if ev.id > last_event_id and sub.can_see(ev):
                        sub.offer(ev)
                sub.last_id = last_event_id
            self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        sub.close()
        with self._lock:
            try:
                self._subs.remove(sub)
            except ValueError:
                pass

    # ---- 观测 ----
    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "published": self._published,
                "last_id": self._next - 1,
                "subscribers": len(self._subs),
                "ring_size": self._ring.maxlen,
                "ring_oldest_id": self._ring[0].id if self._ring else None,
                "uptime_s": round(time.monotonic() - self._start, 1),
            }

    def __len__(self) -> int:
        with self._lock:
            return len(self._subs)


# ── SSE 序列化 ───────────────────────────────────────────────────────────


def sse_format(ev: Event) -> bytes:
    """单条事件的 SSE 帧。``data`` 里换行会被拆成多行 data（SSE 规范）。"""
    body = json.dumps(ev.payload(), ensure_ascii=False, default=str)
    lines = [f"id: {ev.id}", f"event: {ev.name}"]
    for line in body.splitlines() or [""]:
        lines.append(f"data: {line}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def sse_comment(text: str = "ping") -> bytes:
    """SSE 注释帧，用作心跳（客户端会忽略）。"""
    return f": {text} {int(time.time())}\n\n".encode("utf-8")


SSE_HEADERS: tuple[tuple[str, str], ...] = (
    ("Content-Type", "text/event-stream; charset=utf-8"),
    ("Cache-Control", "no-cache, no-transform"),
    ("Connection", "keep-alive"),
    ("X-Accel-Buffering", "no"),
)


def sse_stream(sub: Subscriber, heartbeat_s: float = 15.0, stop: threading.Event | None = None) -> Iterator[bytes]:
    """把订阅者变成 SSE 字节流。调用方负责在客户端断开时 ``unsubscribe``。

    心跳保证代理/隧道不会把空闲连接当死连接掐掉，同时让写失败能尽早暴露。
    """
    try:
        while not sub.closed:
            if stop is not None and stop.is_set():
                return
            ev = sub.get(timeout=heartbeat_s)
            if ev is None:
                yield sse_comment()
                continue
            sub.last_id = ev.id
            yield sse_format(ev)
    finally:
        sub.close()


def parse_last_event_id(header_value: str | None, query_value: str | None = None) -> int | None:
    """``Last-Event-ID`` 头优先，其次 ``?last_event_id=`` 查询参数。非法值当没有。"""
    for raw in (header_value, query_value):
        if not raw:
            continue
        try:
            val = int(str(raw).strip())
        except (TypeError, ValueError):
            continue
        if val >= 0:
            return val
    return None
