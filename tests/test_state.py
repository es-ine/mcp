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
"""Unit tests for ine_mcp.state (shared catalogs and stateless tv validation)."""

from ine_mcp.state import (
    EmptyOperationsRegistry,
    OperationsCatalog,
    TablesCatalog,
    build_source,
    check_tv_format,
    diagnose_tv,
)


class FakeClock:
    """Manually advanced clock."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


# Metadata of a table 'T': variable 70 whose values use FK_Variable 115, and variable 18.
GROUP_IDS = {"70", "18"}
VALUES = [{"Id": 31, "FK_Variable": 115}, {"Id": 452, "FK_Variable": 18}]


# ---------------------------------------------------------------------------
# OperationsCatalog
# ---------------------------------------------------------------------------

def test_catalog_resolves_by_id_and_by_code_case_insensitive():
    catalog = OperationsCatalog()
    catalog.register([{"Id": 25, "Codigo": "IPC", "Nombre": "Consumer Price Index"}])
    assert catalog.resolve("25")["name"] == "Consumer Price Index"
    assert catalog.resolve("ipc")["id"] == "25"
    assert catalog.resolve(" IPC ")["id"] == "25"


def test_catalog_returns_none_for_unknown_operation():
    catalog = OperationsCatalog()
    catalog.register([{"Id": 25, "Codigo": "IPC"}])
    assert catalog.resolve("999") is None
    assert catalog.get("999") == {}


def test_catalog_ignores_malformed_items():
    catalog = OperationsCatalog()
    catalog.register([None, "text", {"Nombre": "no id"}])
    assert catalog.resolve("anything") is None


# ---------------------------------------------------------------------------
# TablesCatalog and build_source
# ---------------------------------------------------------------------------

def test_build_source_includes_operation_table_url_filters_and_period():
    operations = OperationsCatalog()
    operations.register([{"Id": 25, "Codigo": "IPC", "Nombre": "Consumer Price Index"}])
    tables = TablesCatalog()
    tables.register("25", [{"Id": 1, "Nombre": "Some table"}, {"Id": "T", "Nombre": "Table T"}])
    source = build_source("T", ["115:31"], "latest", tables, operations)
    assert source["operation"] == {"id": "25", "name": "Consumer Price Index"}
    assert source["table"]["name"] == "Table T"
    assert source["table"]["url"].endswith("t=T")
    assert source["applied_filters"] == ["115:31"]
    assert source["period"] == "latest"


def test_build_source_for_a_table_never_listed_keeps_the_url():
    source = build_source("T", [], "latest", TablesCatalog(), OperationsCatalog())
    assert source["table"] == {"id": "T", "name": None,
                               "url": "https://www.ine.es/jaxiT3/Tabla.htm?t=T"}
    assert source["operation"] == {"id": None, "name": None}


def test_tables_catalog_ignores_malformed_items():
    tables = TablesCatalog()
    tables.register("25", [None, {"Nombre": "no id"}])
    assert tables.get("anything") == {}


# ---------------------------------------------------------------------------
# check_tv_format
# ---------------------------------------------------------------------------

def test_check_tv_format_accepts_valid_filters():
    assert check_tv_format(["115:31", "18:452", "18:", " 3:1 "]) is None


def test_check_tv_format_rejects_malformed_filters():
    for bad in ["abc", "115", ":31", "115:31:2", "a:1"]:
        assert "does not match format" in check_tv_format([bad])


# ---------------------------------------------------------------------------
# diagnose_tv
# ---------------------------------------------------------------------------

def test_diagnose_tv_accepts_valid_filters():
    assert diagnose_tv("T", ["115:31", "18:452", "18:"], GROUP_IDS, VALUES) is None


def test_diagnose_tv_detects_group_id_used_instead_of_fk_variable():
    error = diagnose_tv("T", ["70:31"], GROUP_IDS, VALUES)
    assert "instead of 'FK_Variable'" in error


def test_diagnose_tv_allows_group_id_that_is_also_a_real_fk_variable():
    # Variable 18 is both a group Id and the FK_Variable of its values.
    assert diagnose_tv("T", ["18:452"], GROUP_IDS, VALUES) is None


def test_diagnose_tv_rejects_unknown_variable_and_unknown_value():
    assert "is not a variable" in diagnose_tv("T", ["999:1"], GROUP_IDS, VALUES)
    assert "does not exist" in diagnose_tv("T", ["115:99"], GROUP_IDS, VALUES)


# ---------------------------------------------------------------------------
# EmptyOperationsRegistry
# ---------------------------------------------------------------------------

def test_empty_operations_expire_after_ttl():
    clock = FakeClock()
    registry = EmptyOperationsRegistry(ttl=100, clock=clock)
    key = ("25", None, 0)
    assert registry.is_known_empty(key) is False
    registry.mark(key)
    assert registry.is_known_empty(key) is True
    clock.now = 100
    assert registry.is_known_empty(key) is False
