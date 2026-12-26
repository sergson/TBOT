# core/registry.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0

from typing import Dict, Type, Optional, List
from .logger import perf_logger
from . import registration
import re

logger = perf_logger.get_logger('registry', 'app')

class BotRegistry:
    """Central registry with inheritance support and fixed model name."""
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._models = {}
            cls._instance._pending = {}
        return cls._instance

    def register(self, cls: Type) -> Type:
        """Registration under the unified `_name` / `_inherit` contract (2.1)."""
        name = getattr(cls, '_name', None)
        inherit = getattr(cls, '_inherit', None)
        logger.debug(f"Register: cls={cls.__name__}, name={name}, inherit={inherit}")

        if name and not re.match(r'^[a-zA-Z0-9_.]+$', name):
            raise ValueError(f"Invalid _name '{name}': must match [a-zA-Z0-9_.]+")

        kind = registration.classify(name, inherit, self._models.__contains__)

        if kind == registration.DECL_NONE:
            logger.debug(f"Register: {cls.__name__} does not participate in inheritance system")
            return cls

        if kind == registration.DECL_ERROR:
            raise registration.repeated_name_error(
                name, self._models.get(name), cls)

        if kind == registration.DECL_NEW:
            self._models[name] = cls
            logger.debug(f"Register: Registered new model '{name}'")
            self._apply_pending(name)
            return cls

        if not registration.base_ready(kind, inherit, self._models.__contains__):
            self._pending.setdefault(inherit, []).append((kind, cls))
            logger.debug(
                f"Register: Deferred {kind} for '{inherit}' from {cls.__name__}")
            return cls

        return self._merge(kind, cls, inherit)

    def _merge(self, kind: str, cls: Type, inherit: str) -> Type:
        base_cls = self._models[inherit]
        if kind == registration.DECL_PROTOTYPE:
            target_name = getattr(cls, '_name', None) or inherit
        else:
            target_name = inherit
        try:
            merged = type(target_name, (cls, base_cls), {})
        except TypeError as e:
            raise registration.mro_error(
                kind, cls, base_cls, target_name) from e
        self._models[target_name] = merged
        if kind == registration.DECL_PROTOTYPE:
            logger.debug(
                f"Register: Prototype '{target_name}' from '{inherit}'")
        else:
            logger.debug(
                f"Register: Applied extension to '{target_name}' "
                f"from {cls.__name__}")
        return merged

    def _apply_pending(self, base_name: str):
        """Apply deferred requests that waited for the `base_name` base."""
        entries = self._pending.pop(base_name, None)
        if not entries:
            return
        for kind, cls in entries:
            try:
                self._merge(kind, cls, base_name)
            except Exception as e:
                logger.error(
                    f"Register: pending {kind} for '{base_name}' from "
                    f"{cls.__name__} failed: {e}")

    def flush_pending(self, report_unresolved: bool = True) -> int:
        """Report requests whose base never appeared."""
        if not self._pending:
            return 0
        pending = self._pending
        self._pending = {}
        if report_unresolved:
            for base_name, entries in pending.items():
                classes = ', '.join(c.__name__ for _, c in entries)
                logger.error(
                    f"Register: {len(entries)} declaration(s) wait for "
                    f"unknown base '{base_name}': {classes} — not registered")
        return len(pending)

    def get_model(self, name: str) -> Optional[Type]:
        return self._models.get(name)

    def list_models(self):
        return list(self._models.keys())


bot_registry = BotRegistry()

def auto_reg(cls):
    logger.debug(f"Auto_reg decorating {cls.__name__}")
    return bot_registry.register(cls)