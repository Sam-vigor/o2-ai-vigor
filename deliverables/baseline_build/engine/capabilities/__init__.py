"""Versioned deterministic atomic capabilities package (Layer 1).

Importing this package registers all 12 built-in capabilities into the registry.
"""

from engine.capabilities.registry import (
    export_capability_catalog,
    get_capability_entry,
    load_all_capabilities,
    make_outcome,
    register_capability,
    resolve_capability,
)

load_all_capabilities()

__all__ = [
    "export_capability_catalog",
    "get_capability_entry",
    "load_all_capabilities",
    "make_outcome",
    "register_capability",
    "resolve_capability",
]
