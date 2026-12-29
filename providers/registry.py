"""Provider registry: ordered providers per category, fallback, market routing.

Adding a provider = write one adapter class and decorate it with @register("name").
Which providers are used, in what order, is decided by config/sources.yaml only.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from config import CATEGORIES, load_sources
from providers.base import CATEGORY_INTERFACES, NotConfigured, NotCovered, Provider, ProviderError
from providers.markets import covers

log = logging.getLogger(__name__)

_CLASSES: dict[str, type[Provider]] = {}


def register(name: str):
    def deco(cls: type[Provider]) -> type[Provider]:
        cls.name = name
        _CLASSES[name] = cls
        return cls
    return deco


def registered() -> dict[str, type[Provider]]:
    _load_builtin()
    return dict(_CLASSES)


def supports(cls: type[Provider], category: str) -> bool:
    return issubclass(cls, CATEGORY_INTERFACES[category])


class NoProviderAvailable(ProviderError):
    """No enabled provider covers this category for the ticker's market."""


class AllProvidersFailed(ProviderError):
    def __init__(self, category: str, errors: list[tuple[str, str]]):
        self.errors = errors
        detail = "; ".join(f"{p}: {e}" for p, e in errors)
        super().__init__(f"all {category} providers failed ({detail})")


# Callback signature: (category, provider_name, status, error, records)
AttemptCallback = Callable[[str, str, str, str | None, int | None], None]


@dataclass
class Entry:
    category: str
    cfg: dict[str, Any]
    cls: type[Provider] | None

    @property
    def name(self) -> str:
        return str(self.cfg.get("name"))

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))


class Registry:
    def __init__(self, sources: dict[str, list[dict]] | None = None,
                 classes: dict[str, type[Provider]] | None = None):
        self.classes = classes if classes is not None else registered()
        self.sources = sources if sources is not None else load_sources()
        self._instances: dict[tuple[str, str], Provider] = {}

    def entries(self, category: str) -> list[Entry]:
        return [Entry(category, cfg, self.classes.get(str(cfg.get("name"))))
                for cfg in self.sources.get(category, [])]

    def instance(self, category: str, name: str) -> Provider:
        key = (category, name)
        if key not in self._instances:
            entry = next((e for e in self.entries(category) if e.name == name), None)
            if entry is None or entry.cls is None:
                raise ProviderError(f"unknown provider '{name}' for {category}")
            self._instances[key] = entry.cls(entry.cfg)
        return self._instances[key]

    def providers_for(self, category: str, market: str) -> list[Provider]:
        out = []
        for e in self.entries(category):
            if not e.enabled:
                continue
            if e.cls is None:
                log.warning("provider not registered", extra={"provider": e.name, "category": category})
                continue
            if not supports(e.cls, category):
                log.warning("provider does not implement category",
                            extra={"provider": e.name, "category": category})
                continue
            if not covers(e.cfg.get("markets"), market):
                continue
            out.append(self.instance(category, e.name))
        return out

    def fetch(self, category: str, market: str, method: str, *args,
              on_attempt: AttemptCallback | None = None, **kwargs) -> tuple[Any, str]:
        """Call `method` on the first provider that succeeds. Returns (result, provider_name)."""
        providers = self.providers_for(category, market)
        if not providers:
            raise NoProviderAvailable(f"no enabled {category} provider covers market {market}")
        errors: list[tuple[str, str]] = []
        skipped: list[tuple[str, str]] = []
        for p in providers:
            try:
                result = getattr(p, method)(*args, **kwargs)
            except (NotConfigured, NotCovered) as exc:
                skipped.append((p.name, str(exc)))
                if on_attempt:
                    on_attempt(category, p.name, "skipped", str(exc), None)
                continue
            except Exception as exc:  # noqa: BLE001
                msg = str(exc) or exc.__class__.__name__
                errors.append((p.name, msg))
                log.warning("provider failed", extra={"provider": p.name, "category": category,
                                                      "error": msg})
                if on_attempt:
                    on_attempt(category, p.name, "error", msg, None)
                continue
            n = _count(result)
            if on_attempt:
                on_attempt(category, p.name, "ok" if n else "empty", None, n)
            return result, p.name
        if not errors:
            raise NoProviderAvailable("; ".join(m for _, m in skipped))
        raise AllProvidersFailed(category, errors)


def _count(result: Any) -> int | None:
    if result is None:
        return 0
    if hasattr(result, "prices"):
        return len(result.prices)
    try:
        return len(result)
    except TypeError:
        return 1


_loaded = False


def _load_builtin() -> None:
    """Import built-in adapters so their @register decorators run."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    from providers import (  # noqa: F401
        alpha_vantage,
        cse,
        finnhub,
        reddit,
        sec_edgar,
        sgx,
        stocktwits,
        yfinance_provider,
    )


__all__ = ["CATEGORIES", "Registry", "register", "registered", "supports",
           "NoProviderAvailable", "AllProvidersFailed"]
