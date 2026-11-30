"""ref：对外的内容锚，与 provider 句柄解耦。

一句话：ref 不随「重绘」失效，只在「语义变了」时失效。

- 对外 ref 形如 ``R1a2b3c``（内容锚），人类可读标签另给（如 ``R1a2b3c:button:提交``）
- anchor = role + 归一化名字 + 祖先路径哈希；同一元素重新出现 → 同一个 anchor
- provider 的句柄（``@s1b…:e8`` / ``element_token``）只存在本模块里，不外泄
- 同一窗口内 anchor 冲突 → 标记为 ambiguous，动作时拒绝而不是猜
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from .errors import VerbError

# 会让名字每秒变化的片段：进度、倒计时、百分比、相对时间
_VOLATILE = re.compile(
    r"\d{1,3}:\d{2}(?::\d{2})?"      # 00:16 / 01:02:03
    r"|\b\d{1,3}\s*%"                # 45%
    r"|\b\d+\s*(?:秒|分钟|小时|天)前"  # 3分钟前
    r"|\b\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}\b",
)
_WS = re.compile(r"\s+")


def normalize_name(name: str | None) -> str:
    """名字归一化：去掉实时变化片段、压空白、去首尾标点。

    这是 ref 能扛住「自动播放的进度每秒变」的关键。
    """
    if not name:
        return ""
    text = _VOLATILE.sub(" ", name)
    text = _WS.sub(" ", text).strip()
    # 进度被摘掉后常留下分隔符（"视频 00:16/59:59" → "视频 /"），一并去掉
    return text.strip(" \t\r\n·•|—-/（）()[]【】")


def anchor_id(role: str, norm_name: str, parent_path: Iterable[str]) -> str:
    """稳定 id：同样的语义三元组 → 同样的 anchor。"""
    path = "/".join(parent_path)
    digest = hashlib.sha1(f"{role}\x1f{norm_name}\x1f{path}".encode()).hexdigest()
    return "R" + digest[:6]


@dataclass
class ElementRecord:
    """provider 报上来的一个元素（一次快照内）。"""

    handle: str                     # provider 句柄，绝不外泄
    role: str
    name: str = ""
    value: str = ""
    bounds: tuple[int, int, int, int] | None = None
    parent_path: tuple[str, ...] = ()
    states: dict[str, Any] = field(default_factory=dict)

    @property
    def norm_name(self) -> str:
        return normalize_name(self.name)

    @property
    def anchor(self) -> str:
        return anchor_id(self.role, self.norm_name, self.parent_path)

    def label(self) -> str:
        return f"{self.anchor}:{self.role}:{self.norm_name or '(无名)'}"


@dataclass
class ResolvedRef:
    """对外返回的 ref 描述。"""

    ref: str
    label: str
    role: str
    name: str
    bounds: tuple[int, int, int, int] | None
    version: int = 0

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ref": self.ref, "label": self.label, "role": self.role, "name": self.name}
        if self.bounds:
            out["bounds"] = list(self.bounds)
        if self.version:
            out["ref_version"] = self.version
        return out


# ref 的作用域，写在报错里：跨连接失效是设计约束，不是 bug（实测）
SCOPE_HINT = (
    "ref 只在**拿到它的那条 MCP 会话**里有效（一条连接 = 一个 dv 进程 = 一张锚点表，TTL 300s）："
    "同一条会话内可以跨多次调用复用；换一条连接（客户端重开进程）就没了 —— "
    "此时只能重新 `snapshot`/`find` 拿新 ref。"
)


class AnchorStore:
    """anchor → provider 句柄的映射表（按 provider 分区）。

    S2-3 版本化：每次 register_snapshot 自增全局版本号；resolve 时可传 ref_version
    校验，不匹配就报 stale_ref（防止快照漂移）。
    """

    def __init__(self, ttl_s: float = 300.0) -> None:
        self.ttl_s = ttl_s
        # provider -> anchor -> (ElementRecord, registered_at)
        self._live: dict[str, dict[str, tuple[ElementRecord, float]]] = {}
        # provider -> anchor -> [候选 ElementRecord]：快照内冲突
        self._ambiguous: dict[str, dict[str, list[ElementRecord]]] = {}
        # S2-3: provider -> 全局版本号（每次 register_snapshot 自增）
        self._version: dict[str, int] = {}
        # S2-3: provider -> anchor -> 注册时的版本号
        self._anchor_version: dict[str, dict[str, int]] = {}

    def _bump(self, provider: str) -> int:
        v = self._version.get(provider, 0) + 1
        self._version[provider] = v
        return v

    def version_for(self, provider: str) -> int:
        """当前 provider 的全局版本号。"""
        return self._version.get(provider, 0)

    # ---------- 写入 ----------
    def register_snapshot(
        self, provider: str, elements: Iterable[ElementRecord], scope: str = "", *, merge: bool = False
    ) -> list[ResolvedRef]:
        """吞下一次快照，返回可对外的 ref 列表（不含冲突项）。

        ``scope`` 是会话命名空间：带 session 取到的快照，其句柄只在该会话里有效
        （ad 的 ``--session`` 语义）。不区分 scope 会互相覆盖 —— 会话一结束，
        用它的句柄就变成 "Snapshot not found"。

        ``merge=True`` 用于**部分结果**（find / query）：把本次命中的锚追加进表，
        不覆盖上一次 snapshot 注册的锚。否则「snapshot 拿 ref → set_value 成功 →
        find 查一下 → 再用原 ref」会报 stale_ref（实测）。
        ``merge=False``（snapshot 整棵树）仍然整体替换：树上没有的元素理应失效。
        """
        buckets: dict[str, list[ElementRecord]] = {}
        for el in elements:
            buckets.setdefault(el.anchor, []).append(el)

        live: dict[str, tuple[ElementRecord, float]] = {}
        ambiguous: dict[str, list[ElementRecord]] = {}
        now = time.time()
        for anchor, items in buckets.items():
            if len(items) == 1:
                live[anchor] = (items[0], now)
            else:
                ambiguous[anchor] = items

        key = _scope_key(provider, scope)
        # S2-3: 每次 register_snapshot 自增版本号
        v = self._bump(provider)
        av_map = dict(self._anchor_version.get(key, {}))
        if merge:
            # 追加：这次唯一的锚覆盖同锚的旧项并解除旧的冲突；
            # 这次冲突的锚把旧的唯一项降级（同一快照里出现多个同锚元素，不能猜）
            bucket = dict(self._live.get(key, {}))
            amb_bucket = dict(self._ambiguous.get(key, {}))
            for anchor, item in live.items():
                bucket[anchor] = item
                amb_bucket.pop(anchor, None)
                av_map[anchor] = v
            for anchor, items in ambiguous.items():
                bucket.pop(anchor, None)
                amb_bucket[anchor] = items
                av_map[anchor] = v
            self._live[key] = bucket
            self._ambiguous[key] = amb_bucket
        else:
            self._live[key] = live
            self._ambiguous[key] = ambiguous
            for anchor in live:
                av_map[anchor] = v
        self._anchor_version[key] = av_map

        return [
            ResolvedRef(rec.anchor, rec.label(), rec.role, rec.norm_name, rec.bounds,
                        av_map.get(anchor, v))
            for anchor, (rec, _) in live.items()
        ]

    # ---------- 读取 ----------
    def resolve(self, provider: str, ref: str, scope: str = "") -> ElementRecord:
        anchor = _as_anchor(ref)
        return self._resolve_in(_scope_key(provider, scope), provider, ref, anchor)

    def version_for_ref(self, provider: str, ref: str, scope: str = "") -> int:
        anchor = _as_anchor(ref)
        return self._anchor_version.get(_scope_key(provider, scope), {}).get(anchor, 0)

    def resolve_versioned(
        self, provider: str, ref: str, scope: str = "", ref_version: int = 0
    ) -> ElementRecord:
        """带版本校验的 resolve：ref_version 不匹配 → stale_ref（快照已漂移）。"""
        anchor = _as_anchor(ref)
        key = _scope_key(provider, scope)
        av = self._anchor_version.get(key, {}).get(anchor, 0)
        if ref_version and ref_version != av:
            raise VerbError(
                "stale_ref",
                f"{ref} 版本不匹配（请求 {ref_version}，当前 {av}），快照已漂移。",
                provider=provider,
                ref_version=ref_version,
                current_version=av,
            )
        return self._resolve_in(key, provider, ref, anchor)

    def _resolve_in(self, key: str, provider: str, ref: str, anchor: str) -> ElementRecord:
        amb = self._ambiguous.get(key, {}).get(anchor)
        if amb:
            raise VerbError(
                "ambiguous_ref",
                f"{ref} 在同一窗口命中 {len(amb)} 个元素，拒绝猜",
                candidates=[
                    {"role": e.role, "name": e.name, "bounds": list(e.bounds) if e.bounds else None}
                    for e in amb
                ],
            )
        entry = self._live.get(key, {}).get(anchor)
        if entry is None:
            raise VerbError(
                "stale_ref",
                f"{ref} 没有在本 provider({provider}) 的最近快照里注册过。"
                f"{SCOPE_HINT}",
                provider=provider,
            )
        rec, at = entry
        if self.ttl_s and time.time() - at > self.ttl_s:
            raise VerbError(
                "stale_ref",
                f"{ref} 超过 {self.ttl_s:.0f}s 未刷新。{SCOPE_HINT}",
                provider=provider,
            )
        return rec

    def known(self, provider: str, ref: str, scope: str = "") -> bool:
        anchor = _as_anchor(ref)
        return anchor in self._live.get(_scope_key(provider, scope), {})

    def invalidate(self, provider: str, ref: str | None = None, scope: str = "") -> None:
        key = _scope_key(provider, scope)
        if ref is None:
            self._live.pop(key, None)
            self._ambiguous.pop(key, None)
            self._anchor_version.pop(key, None)
        else:
            anchor = _as_anchor(ref)
            self._live.get(key, {}).pop(anchor, None)
            self._ambiguous.get(key, {}).pop(anchor, None)
            self._anchor_version.get(key, {}).pop(anchor, None)

    def stats(self, provider: str, scope: str = "") -> dict[str, int]:
        key = _scope_key(provider, scope)
        return {
            "live": len(self._live.get(key, {})),
            "ambiguous": len(self._ambiguous.get(key, {})),
        }


def _scope_key(provider: str, scope: str = "") -> str:
    """anchor 表的键：provider + 会话命名空间。默认命名空间用空串。"""
    return f"{provider}|{scope}"


def _as_anchor(ref: str) -> str:
    """接受 ``R1a2b3c`` 或人类可读的 ``R1a2b3c:button:提交``。"""
    if not isinstance(ref, str) or not ref:
        raise VerbError("stale_ref", "ref 为空")
    return ref.split(":", 1)[0]
