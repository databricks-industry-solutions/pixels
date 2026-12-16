"""
Unity Catalog table-name validation for the gateway.

This module imports only the standard library, so it can be imported (and
unit-tested) without the gateway's SQL, SDK, or web dependencies. Importing it
still runs ``utils/__init__.py``, which imports ``dbx.pixels.logging``.
:mod:`utils.sql_client` re-exports :func:`validate_table_name` for existing callers.
"""

import re

# catalog.schema.table — alphanumeric, underscores, hyphens, and backticks.
TABLE_NAME_RE = re.compile(r"^[\w\-\`]+\.[\w\-\`]+\.[\w\-\`]+$")


def is_valid_table_name(name: str) -> bool:
    """``True`` when *name* looks like ``catalog.schema.table``."""
    return bool(TABLE_NAME_RE.match(name))


def validate_table_name(name: str) -> str:
    """
    Validate that *name* looks like ``catalog.schema.table``.

    Table names are SQL identifiers and **cannot** be sent as bind parameters,
    so we must verify them before interpolation to prevent injection.
    """
    if not is_valid_table_name(name):
        raise ValueError(
            f"Invalid table name '{name}'. "
            "Expected format: catalog.schema.table (alphanumeric, underscores, hyphens)."
        )
    return name
