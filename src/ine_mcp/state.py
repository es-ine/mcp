# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------ 
# Copyright (C) [2025] Instituto Nacional de Estadística 
# 
# Este archivo forma parte del proyecto INE MCP. 
# 
# Licenciado bajo la Licencia Pública de la Unión Europea (EUPL) v.1.2. 
# Puede obtener una copia de la licencia en la raiz de este proyecto o en: 
# https://eupl.eu/1.2/es/ 
# 
# A menos que se indique lo contrario, este software se distribuye 
# "TAL CUAL", SIN GARANTÍAS NI CONDICIONES DE NINGÚN TIPO. 
# Consulte la licencia para conocer los términos específicos. 
# ------------------------------------------------------------------------------ 
# Copyright (C) [2025] National Institute of Statistics 
# 
# This file is part of the INE MCP project. 
# 
# Licensed under the European Union Public License (EUPL) v.1.2. 
# You can obtain a copy of the license at the root of this project or at: 
# https://eupl.eu/1.2/es/ 
# 
# Unless otherwise indicated, this software is distributed 
# "AS IS", WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND. 
# See the license for specific terms. 
# ------------------------------------------------------------------------------ 

"""Shared catalogs and stateless validation for the INE workflow.

The server does NOT remember what each client has queried and does not
enforce the order of the steps: any query is accepted, and only identifiers
that are malformed or unknown to INE are rejected.
What is kept in memory here is public data, identical for every client
(operations and tables already seen), so it is shared by all of them and
works the same over stdio, over HTTP and across several server replicas.
"""

import re
import time
from typing import Callable, Hashable, Optional

from .cache import TTLCache
from .config import EMPTY_OPERATION_TTL, INE_TABLE_URL

# Format of a 'tv' filter: 'FK_Variable:Id', or 'FK_Variable:' for all values.
TV_PATTERN = re.compile(r"^\d+:\d*$")


class OperationsCatalog:
    """Registry of the INE statistical operations seen so far.

    The catalog is public data, identical for every client, so a single
    instance is shared by all of them. Operations can be resolved either by
    numeric id or by (case-insensitive) code, e.g. '25' or 'IPC'.
    """

    def __init__(self) -> None:
        """Creates an empty catalog."""
        self._by_id: dict[str, dict] = {}      # id -> {"id", "code", "name"}
        self._aliases: dict[str, str] = {}     # uppercase code -> id

    def register(self, items: Optional[list]) -> None:
        """Adds API operation objects (with 'Id', 'Codigo', 'Nombre') to the catalog."""
        for it in items or []:
            if not isinstance(it, dict) or it.get("Id") is None:
                continue
            oid = str(it["Id"])
            self._by_id[oid] = {"id": oid, "code": it.get("Codigo"), "name": it.get("Nombre")}
            if it.get("Codigo"):
                self._aliases[str(it["Codigo"]).upper()] = oid

    def resolve(self, operation_id: str) -> Optional[dict]:
        """Returns the operation matching an id or code, or None if unknown."""
        key = str(operation_id).strip()
        if key in self._by_id:
            return self._by_id[key]
        oid = self._aliases.get(key.upper())
        return self._by_id.get(oid) if oid else None

    def get(self, operation_id) -> dict:
        """Returns the operation with exactly this id, or an empty dict."""
        return self._by_id.get(str(operation_id), {})


class TablesCatalog:
    """Names and operations of the tables listed so far (public data, shared).

    Only used to enrich the 'source' of the data. A table that this server
    instance has not listed yet (e.g. another replica listed it) is still
    queryable; its source then lacks the table and operation names.
    """

    def __init__(self) -> None:
        """Creates an empty catalog."""
        self._tables: dict[str, dict] = {}   # table_id -> {"name", "operation_id"}

    def register(self, operation_id: str, items: Optional[list]) -> None:
        """Records the tables returned by TABLAS_OPERACION for an operation."""
        for it in items or []:
            if isinstance(it, dict) and it.get("Id") is not None:
                self._tables[str(it["Id"])] = {"name": it.get("Nombre"), "operation_id": operation_id}

    def get(self, table_id: str) -> dict:
        """Returns {'name', 'operation_id'} for a known table, or an empty dict."""
        return self._tables.get(str(table_id), {})


def build_source(
    table_id: str,
    tv: list[str],
    period: str,
    tables: TablesCatalog,
    operations: OperationsCatalog,
) -> dict:
    """Builds the 'source' object (operation, table with public URL, filters, period).

    Args:
        table_id: Table the data comes from.
        tv: Filters applied to the query.
        period: Human-readable description of the applied period.
        tables: Shared tables catalog (table name and operation).
        operations: Shared operations catalog (operation name).
    """
    table = tables.get(table_id)
    op_id = table.get("operation_id")
    op = operations.get(op_id) if op_id is not None else {}
    return {
        "operation": {"id": op.get("id", op_id), "name": op.get("name")},
        "table": {
            "id": table_id,
            "name": table.get("name"),
            "url": INE_TABLE_URL.format(table_id=table_id),
        },
        "applied_filters": tv,
        "period": period,
    }


# ---------------------------------------------------------------------------
# Stateless validation of 'tv' filters
# ---------------------------------------------------------------------------

def check_tv_format(tv: list[str]) -> Optional[str]:
    """Returns an error message if a 'tv' filter is malformed, or None if all are well formed."""
    for raw in tv:
        if not TV_PATTERN.match(raw.strip()):
            return (f"Filter '{raw}' does not match format 'FK_Variable:Id' (e.g., '115:31', or '18:' "
                    f"for all values of variable 18).")
    return None


def diagnose_tv(
    table_id: str,
    tv: list[str],
    group_ids: set[str],
    values: list[dict],
) -> Optional[str]:
    """Explains why INE rejected some 'tv' filters, using the table's own metadata.

    Used only after INE refused a data request: INE answers HTTP 500 to
    unknown identifiers, which is otherwise indistinguishable from an outage.

    Args:
        table_id: Table queried.
        tv: Filters sent.
        group_ids: Ids of the table's variables (GRUPOS_TABLA).
        values: Value objects of all those variables (VALORES_GRUPOSTABLA, det=0).

    Returns:
        A message describing the first invalid filter, or None if all are valid.
    """
    fks = {str(v["FK_Variable"]) for v in values if v.get("FK_Variable") is not None}
    pairs = {(str(v["FK_Variable"]), str(v["Id"])) for v in values
             if v.get("FK_Variable") is not None and v.get("Id") is not None}
    for raw in tv:
        f = raw.strip()
        fk, _, vid = f.partition(":")

        # A group Id is only a mistake when it is not ALSO a real FK_Variable:
        # both numbering spaces can overlap.
        if fk in group_ids and fk not in fks:
            return (
                f"In filter '{f}' you used the variable/group Id ('{fk}') from "
                f"ine_select_multiple_table_groups instead of 'FK_Variable'. Build each pair from "
                f"the value objects returned by ine_select_multiple_values: 'FK_Variable:Id'."
            )
        if fk not in fks:
            return (f"In filter '{f}', variable '{fk}' is not a variable of table {table_id}. "
                    f"Use the 'FK_Variable' returned by ine_select_multiple_values for this table.")
        if vid and (fk, vid) not in pairs:
            return (f"In filter '{f}', value '{vid}' does not exist for variable '{fk}' in table "
                    f"{table_id}. Use an 'Id' returned by ine_select_multiple_values.")
    return None


class EmptyOperationsRegistry:
    """Remembers, for a while, operations that returned no tables.

    Entries expire, so a transient empty response from INE does not rule an
    operation out for the lifetime of the process.
    """

    def __init__(
        self,
        ttl: float = EMPTY_OPERATION_TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Creates an empty registry.

        Args:
            ttl: Seconds an entry stays valid.
            clock: Time source (injectable for tests).
        """
        self._ttl = ttl
        self._cache = TTLCache(clock)

    def mark(self, key: Hashable) -> None:
        """Remembers that the operation identified by 'key' returned no tables."""
        self._cache.set(key, True, self._ttl)

    def is_known_empty(self, key: Hashable) -> bool:
        """True if 'key' was marked as empty and the entry has not expired."""
        return self._cache.get(key, self._ttl) is not None
