# core/registration.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0

"""Unified registration contract for `_name` / `_inherit` (see the current edits doc, 2.1).

| # | Declared                        | Kind          |
|---|----------------------------------|---------------|
| 1 | `_name` only                     | `new`         |
| 2 | `_name` + `_inherit` (different) | `prototype`   |
| 3 | `_inherit` only                  | `extend`      |
| 4 | `_name == _inherit`              | `extend_self` |
| 5 | repeated `_name` without `_inherit` | `error`    |

`prototype` and `extend` require an already registered base; if it is absent,
the request is deferred until the base appears. Unresolved requests are
reported by `flush_pending()` at the end of module loading.
"""

from typing import Callable

DECL_NONE = 'none'
DECL_NEW = 'new'
DECL_PROTOTYPE = 'prototype'
DECL_EXTEND = 'extend'
DECL_EXTEND_SELF = 'extend_self'
DECL_ERROR = 'error'

DEFERRED_KINDS = (DECL_PROTOTYPE, DECL_EXTEND, DECL_EXTEND_SELF)


def classify(name, inherit, is_registered: Callable[[str], bool]) -> str:
    """Declaration kind by `_name` / `_inherit` values."""
    name = name or None
    inherit = inherit or None

    if not name and not inherit:
        return DECL_NONE
    if name and not inherit:
        return DECL_ERROR if is_registered(name) else DECL_NEW
    if name and inherit == name:
        return DECL_EXTEND_SELF
    if name and inherit:
        return DECL_PROTOTYPE
    return DECL_EXTEND


def base_ready(kind: str, inherit, is_registered: Callable[[str], bool]) -> bool:
    """Whether the base is ready for deferred declaration kinds."""
    if kind not in DEFERRED_KINDS:
        return True
    return bool(inherit) and is_registered(inherit)


def repeated_name_error(name: str, existing, new_cls) -> RuntimeError:
    """Error for a repeated `_name` without `_inherit` (case 5)."""
    existing_name = getattr(existing, '__name__', existing)
    return RuntimeError(
        f"Registration conflict: repeated _name '{name}' without _inherit "
        f"(declared by {new_cls.__name__}, already registered by "
        f"{existing_name}); use _inherit for an in-place extension")


def mro_error(kind: str, cls, base_cls, target_name: str) -> RuntimeError:
    """Ancestor incompatibility error — with both sides' names."""
    return RuntimeError(
        f"Registration conflict ({kind}) for '{target_name}': "
        f"{cls.__name__} and {base_cls.__name__} are incompatible "
        f"(inconsistent inheritance) — check _name/_inherit")
