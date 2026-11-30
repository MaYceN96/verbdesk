"""路由：一个动词这次由哪个 provider 执行。

规则（见 ARCHITECTURE.md §5）：
- 按顺序尝试候选 provider（顺序来自配置）
- 只用「声称支持该动词」且「健康」的 provider
- 降级必须出现在回执的 provider 字段里，不静默
"""
from __future__ import annotations

from typing import Any, Sequence

from .errors import VerbError
from .provider import Provider
from .registry import Registry

DEFAULT_ORDER: tuple[str, ...] = ("ad", "cua", "own")


class Router:
    def __init__(
        self,
        registry: Registry,
        providers: dict[str, Provider],
        order: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.registry = registry
        self.providers = dict(providers)
        self.order: list[str] = list(order or DEFAULT_ORDER)
        # 不在 order 里但已注册的 provider 追加到末尾，避免漏掉
        self.order += [n for n in self.providers if n not in self.order]
        self._unhealthy: set[str] = set()

    # ---------- 健康 ----------
    def mark_unhealthy(self, name: str) -> None:
        self._unhealthy.add(name)

    def mark_healthy(self, name: str) -> None:
        self._unhealthy.discard(name)

    def health_sweep(self) -> dict[str, Any]:
        """探测所有 provider；不可用的从路由里剔除。"""
        report: dict[str, Any] = {}
        for name, prov in self.providers.items():
            try:
                report[name] = {"ok": True, "health": prov.health()}
                self.mark_healthy(name)
            except VerbError as exc:
                report[name] = {"ok": False, "error": exc.to_dict()}
                self.mark_unhealthy(name)
            except Exception as exc:  # noqa: BLE001 - 第三方实现不可信
                report[name] = {"ok": False, "error": {"code": "provider_unavailable", "message": str(exc)}}
                self.mark_unhealthy(name)
        return report

    # ---------- 选择 ----------
    def candidates(self, verb: str) -> list[str]:
        spec = self.registry.get(verb)
        out: list[str] = []
        for name in self.order:
            prov = self.providers.get(name)
            if prov is None or name in self._unhealthy:
                continue
            if spec.impl_for(name) is None:
                continue
            if verb not in prov.capabilities():
                continue
            out.append(name)
        if spec.prefer in out:
            out.remove(spec.prefer)
            out.insert(0, spec.prefer)
        return out

    def pick(self, verb: str, prefer: Sequence[str] | None = None) -> tuple[str, Provider]:
        """``prefer`` 按**参数形态**把 provider 提到最前（registry 的 prefer 是静态的）。

        用于「同一个动词，只有某种 provider 能处理这种参数」：无 ref 的 type 只有 cua 有焦点路径。
        """
        cands = self.candidates(verb)
        if prefer:
            head = [n for n in prefer if n in cands]
            cands = head + [n for n in cands if n not in head]
        if not cands:
            spec = self.registry.get(verb)
            declared = [n for n in self.order if spec.impl_for(n) is not None]
            raise VerbError(
                "unsupported_action",
                f"{verb} 没有可用 provider"
                + (f"（登记了 {declared}，但要么未接线要么不健康）" if declared else "（没有任何 provider 登记过）"),
                tried=declared,
            )
        name = cands[0]
        return name, self.providers[name]

    def force(self, name: str, verb: str) -> tuple[str, Provider]:
        """调用方点名用某个 provider（args 里传 provider="cua"）。能力不支持就如实报错。"""
        prov = self.providers.get(name)
        if prov is None:
            raise VerbError("provider_unavailable", f"没有名为 {name!r} 的 provider", known=list(self.providers))
        if self.registry.get(verb).impl_for(name) is None:
            raise VerbError(
                "unsupported_action",
                f"{name} 未登记实现 {verb}（显式点名的 provider 不绕过 registry）",
                provider=name,
            )
        if verb not in prov.capabilities():
            raise VerbError(
                "unsupported_action",
                f"{name} 不支持 {verb}（显式点名的 provider 不降级，避免以为走了另一条路）",
                provider=name,
            )
        return name, prov

    def describe(self) -> dict[str, Any]:
        return {
            "order": self.order,
            "unhealthy": sorted(self._unhealthy),
            "providers": {n: sorted(p.capabilities()) for n, p in self.providers.items()},
        }
