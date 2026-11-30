"""动词表：读 verbs/registry.json，提供查询接口。

registry.json 是唯一来源；VERBS.md 由它生成。这里只做读取与校验，不写回。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = ROOT / "verbs" / "registry.json"


@dataclass(frozen=True)
class VerbSpec:
    id: str
    group: str
    summary: str
    params: tuple[str, ...]
    returns: str
    # provider key -> 上游实现名（None = 该 provider 没这个能力）
    map: dict[str, str | None] = field(default_factory=dict)
    # 该动词优先由谁执行（None = 按全局顺序）。用于「两边都能做，但一边更靠谱」
    prefer: str | None = None

    def impl_for(self, provider: str) -> str | None:
        return self.map.get(provider)

    @property
    def accept_kwargs(self) -> bool:
        """是否接关键字参数（`receipt` 类动词一律接）。"""
        return True


class Registry:
    def __init__(self, data: dict[str, Any], path: Path | None = None) -> None:
        self.path = path or DEFAULT_REGISTRY
        self.updated: str = data.get("updated", "")
        self.providers: dict[str, dict[str, Any]] = data.get("providers", {})
        self._verbs: dict[str, VerbSpec] = {}
        for raw in data.get("verbs", []):
            spec = VerbSpec(
                id=raw["id"],
                group=raw["group"],
                summary=raw.get("summary", ""),
                params=tuple(raw.get("params", ())),
                returns=raw.get("returns", ""),
                map=dict(raw.get("map", {})),
                prefer=raw.get("prefer"),
            )
            if spec.id in self._verbs:
                raise ValueError(f"动词重复定义：{spec.id}")
            self._verbs[spec.id] = spec
        if not self._verbs:
            raise ValueError(f"动词表为空：{self.path}")

    # ---- 查询 ----
    def __len__(self) -> int:
        return len(self._verbs)

    def __contains__(self, verb: str) -> bool:
        return verb in self._verbs

    def get(self, verb: str) -> VerbSpec:
        try:
            return self._verbs[verb]
        except KeyError:
            raise KeyError(f"未定义的动词 {verb!r}（见 VERBS.md）") from None

    def all(self) -> list[VerbSpec]:
        return list(self._verbs.values())

    def by_group(self, group: str) -> list[VerbSpec]:
        return [v for v in self._verbs.values() if v.group == group]

    def groups(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for v in self._verbs.values():
            out[v.group] = out.get(v.group, 0) + 1
        return out

    def implemented_by(self, provider: str) -> list[VerbSpec]:
        return [v for v in self._verbs.values() if v.impl_for(provider) is not None]

    def coverage(self) -> dict[str, dict[str, int]]:
        """provider -> {full, partial, none}，与 VERBS.md 的覆盖总览一致。"""
        stats: dict[str, dict[str, int]] = {}
        for v in self._verbs.values():
            for prov, impl in v.map.items():
                s = stats.setdefault(prov, {"full": 0, "partial": 0, "none": 0})
                if impl is None:
                    s["none"] += 1
                elif any(ch in impl for ch in "()+/"):
                    s["partial"] += 1
                else:
                    s["full"] += 1
        return stats


def load_registry(path: str | Path | None = None) -> Registry:
    p = Path(path) if path else DEFAULT_REGISTRY
    with p.open(encoding="utf-8") as fh:
        return Registry(json.load(fh), p)
