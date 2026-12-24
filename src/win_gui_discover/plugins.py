"""Application adapter plugin system and registry (Idea #90)."""

from __future__ import annotations

import copy
import fnmatch
from typing import Any

from .models import normalize_process_name


class AppAdapter:
    """Base class for app-specific discovery/macro adapters."""

    name: str = ""
    process_patterns: tuple[str, ...] = ()

    def matches(self, process_name: str) -> bool:
        """Return True if this adapter applies to process_name."""
        target = normalize_process_name(process_name).lower()
        if not target:
            return False
        for pat in self.process_patterns:
            norm_pat = normalize_process_name(str(pat)).lower()
            if fnmatch.fnmatchcase(target, norm_pat):
                return True
        return False

    def enhance_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Hook to enrich or adjust a discovered app profile."""
        return profile

    def resolve_action(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Optional hook resolving a semantic action into a step/command payload."""
        return None

    def extra_macros(self) -> dict[str, dict[str, Any]]:
        """Optional hook contributing built-in reusable macros for matched apps."""
        return {}


class PluginRegistry:
    """Thread-safe-simple registry for AppAdapter plugins."""

    def __init__(self) -> None:
        self._adapters: dict[str, AppAdapter] = {}

    def register(self, adapter: AppAdapter, *, overwrite: bool = True) -> None:
        if not isinstance(adapter, AppAdapter):
            raise TypeError("adapter must be an instance of AppAdapter")
        name = str(adapter.name or "").strip()
        if not name:
            raise ValueError("adapter.name must be a non-empty string")
        if name in self._adapters and not overwrite:
            raise ValueError(f"Adapter '{name}' is already registered")
        self._adapters[name] = adapter

    def unregister(self, name: str) -> bool:
        return self._adapters.pop(str(name or "").strip(), None) is not None

    def get(self, name: str) -> AppAdapter | None:
        return self._adapters.get(str(name or "").strip())

    def list_adapters(self) -> list[dict[str, Any]]:
        return [
            {
                "name": adapter.name,
                "process_patterns": list(adapter.process_patterns),
                "extra_macros": sorted((adapter.extra_macros() or {}).keys()),
            }
            for adapter in sorted(self._adapters.values(), key=lambda a: a.name)
        ]

    def match_process(self, process_name: str) -> list[AppAdapter]:
        return [adapter for adapter in self._adapters.values() if adapter.matches(process_name)]

    def apply_adapters_to_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Apply all matching adapters to a deep copy of profile without clobbering existing macros."""
        updated = copy.deepcopy(profile)
        process_name = str(updated.get("process") or "")
        for adapter in self.match_process(process_name):
            enhanced = adapter.enhance_profile(updated)
            if isinstance(enhanced, dict):
                updated = enhanced
            extras = adapter.extra_macros() or {}
            if extras:
                macros = updated.setdefault("macros", {})
                if isinstance(macros, dict):
                    for m_name, m_def in extras.items():
                        if m_name not in macros:
                            macros[m_name] = copy.deepcopy(m_def)
        return updated


_DEFAULT_REGISTRY = PluginRegistry()


def get_default_registry() -> PluginRegistry:
    """Return the shared default PluginRegistry singleton."""
    return _DEFAULT_REGISTRY
