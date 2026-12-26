# modules/collector/components/utils.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.

# modules/collector/components/utils.py
# Copyright (c) 2026 sergson (https://github.com/sergson)
# Licensed under GNU General Public License v3.0
# DISCLAIMER: Trading cryptocurrencies involves significant risk.
# This software is for educational purposes only. Use at your own risk.
# v 0.6.0

import re
from core.logger import perf_logger

logger = perf_logger.get_logger('collector_utils', 'collector')

# Valid unquoted SQLite identifier: [A-Za-z_][A-Za-z0-9_]*
_TABLE_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def safe_table_name(symbol) -> str:
    """Converts a trading pair symbol into a safe SQLite table name.

    2.2: the name must be a valid identifier even without quotes.
    For characters that already produced a valid name, the result is
    unchanged — existing DBs are read as before.
    """
    if not isinstance(symbol, str):
        logger.warning(f"safe_table_name: symbol is not a string: {symbol!r}")
        return "_"
    name = re.sub(r'[^a-zA-Z0-9_]', '_', symbol)
    if not name:
        return "_"
    if name[0].isdigit():
        name = 'c_' + name
    if not _TABLE_RE.match(name):
        # safety net: invalid characters remain after normalization
        name = 'c_' + re.sub(r'[^a-zA-Z0-9_]', '_', name)
    return name