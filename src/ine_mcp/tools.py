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

"""MCP tools of the INE server (the 5-step workflow).

Defines the MCP server instance, the instructions resource and the five tools:
1. ine_select_operation
2. ine_select_multiple_tables
3. ine_select_multiple_table_groups
4. ine_select_multiple_values
5. ine_select_multiple_table_data

The steps are the RECOMMENDED order, not an enforced one: the server keeps no
per-client state, so every tool works on its own and over any transport.
Identifiers are validated against INE itself, and every error says whether it
is a problem of the request ('retryable': false) or a failure of INE
('retryable': true), so the assistant never mistakes an outage for missing data.
"""

import asyncio
import json
from typing import Optional

import httpx

# Fully compatible with mcp[cli] >= 2.1.1 using MCPServer interface
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from .client import UNRETRIED_NEXT_STEP, describe_api_error, ine_get, ine_get_all_pages
from .config import CATALOG_TTL, INE_DISCLAIMER, INE_DISCLAIMER_EN, MAX_DATA_CHARS, METADATA_TTL, instruction_text
from .models import (
    OperationTableFilter,
    SelectMultipleTableDataInput,
    SelectMultipleTableGroupsInput,
    SelectMultipleValuesInput,
    SelectOperationInput,
    SelectTableInput,
    TableDataFilterItem,
    TableGroupFilterItem,
    TableValueFilterItem,
)
from .state import (
    EmptyOperationsRegistry,
    OperationsCatalog,
    TablesCatalog,
    build_source,
    check_tv_format,
    diagnose_tv,
)
from .utils import filter_items, search, search_multiple

# ---------------------------------------------------------------------------
# Server instance and shared state (public data only, identical for every client)
# ---------------------------------------------------------------------------

mcp = MCPServer(
    "ine_mcp",
    instructions=instruction_text,
)

# Operations catalog.
OPERATIONS = OperationsCatalog()
# Names and operations of the tables listed so far (used for the 'source').
TABLES = TablesCatalog()
# Operations that recently returned no tables (avoids pointless retries).
EMPTY_OPERATIONS = EmptyOperationsRegistry()

# ---------------------------------------------------------------------------
# Next-step texts
# ---------------------------------------------------------------------------

NOT_FOUND_NEXT_STEP = (
    "Do not invent data or search the web. First, try other operations or tables using these "
    "tools. If doubt persists, ask the user one or two specific questions whose sole purpose is "
    "to refine their initial query, then repeat the search with the new information. If you "
    "still cannot find the data, respond literally: I cannot find the information in the INE API."
)
STEP_2_NEXT = ("Step 2: Call ine_select_multiple_tables with candidate operation IDs (all in a "
               "SINGLE call) and choose the most suitable table by reading their names.")
STEP_3_NEXT = ("Step 3: Call ine_select_multiple_table_groups with the selected table ID to "
               "identify variables/groups to filter by.")
STEP_4_NEXT = ("Step 4: Call ine_select_multiple_values (SINGLE call, all groups) using the "
               "'Id' of each variable as 'group_id'.")
STEP_5_NEXT = ("Step 5: Call ine_select_multiple_table_data with 'tv' filters in 'FK_Variable:Id' "
               "format taken from returned values. If user specifies no period, latest data "
               "(nult=1) will be used.")


def _error(status: str, message: str, *, retryable: bool = False,
           next_step: Optional[str] = None, **context) -> dict:
    """Builds a structured error: request context, 'error', 'status', 'retryable', 'next_step'."""
    result = {**context, "error": message, "status": status, "retryable": retryable}
    if next_step:
        result["next_step"] = next_step
    return result


def _api_error(e: Exception, **context) -> dict:
    """Structured error for an exception raised while calling INE (see describe_api_error)."""
    return {**context, **describe_api_error(e)}


def _http_status(e: Exception) -> Optional[int]:
    """HTTP status code of an httpx error, or None for any other exception."""
    return e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None


def _ine_status_message(resp) -> Optional[str]:
    """INE sometimes answers HTTP 200 with only {'status': '...'}; returns that message."""
    if isinstance(resp, dict) and "status" in resp and "Data" not in resp:
        return str(resp["status"])
    return None

def _failed(payload: dict) -> bool:
    """True if the call failed completely (global error or entire batch in error)."""
    if "error" in payload:
        return True
    for key in ("results_by_operation", "results_by_table", "results"):
        items = payload.get(key)
        if isinstance(items, list) and items and all(
            isinstance(it, dict) and "error" in it for it in items
        ):
            return True
    return False


def _respond(payload: dict) -> str | CallToolResult:
    """Serializes to JSON; marks isError=True if everything failed."""
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if _failed(payload):
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            is_error=True,
        )
    return text


@mcp.resource("ine://instructions")
def get_instructions() -> str:
    """Return the instruction manual for the INE MCP server."""
    return instruction_text


async def _load_operations_catalog() -> list:
    """Fetches (with cache) the operations catalog and registers its items."""
    catalog = await ine_get_all_pages("OPERACIONES_DISPONIBLES", ttl=CATALOG_TTL)
    OPERATIONS.register(catalog)
    return catalog


async def _table_groups(table_id: str) -> list:
    """Variables (groups) of a table, cached: public, stable metadata."""
    resp = await ine_get(f"GRUPOS_TABLA/{table_id}", ttl=METADATA_TTL)
    return resp if isinstance(resp, list) else []


async def _group_values(table_id: str, group_id: str) -> list:
    """Values of one variable of a table, with det=0 (exposes 'FK_Variable' and 'Id'), cached."""
    resp = await ine_get(f"VALORES_GRUPOSTABLA/{table_id}/{group_id}", [("det", "0")],
                         ttl=METADATA_TTL)
    return resp if isinstance(resp, list) else []


def _unknown_table_error(table_id: str, **context) -> dict:
    """Error for a table identifier INE does not know."""
    return _error(
        "invalid_input",
        f"INE does not know table '{table_id}'. Use a table 'Id' returned by ine_select_multiple_tables.",
        next_step=STEP_2_NEXT, table_id=table_id, **context,
    )


# ---------------------------------------------------------------------------
# Tool 1: Statistical Operations (OPERACIONES_DISPONIBLES)
# ---------------------------------------------------------------------------


@mcp.tool(
    name="ine_select_operation",
    structured_output=False,
    annotations={
        "title": "List INE statistical operations",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ine_select_operation(params: SelectOperationInput) -> str | CallToolResult:
    """
    Use this tool FIRST whenever the user asks for any figure or statistic about Spain:
    population, households, unemployment, employment, prices and inflation (CPI/IPC), GDP,
    wages, housing, tourism, births, deaths, companies... for the whole country, a region
    (comunidad autónoma), a province or a municipality, even if the user does not mention INE.
    It is the entry point to Spain's official statistics (INE, Instituto Nacional de Estadística).
    Never answer such questions from memory or from a web search: call this tool.

    STEP 1 of the recommended flow.

    WHEN TO USE IT:
    Start every official INE statistical query here. It identifies the statistical operation
    before table selection or data extraction.

    INPUT PARAMETERS (What it receives):
    - params.queries (optional, list[str], max. 15 terms): Rich list of search terms derived from
      the user's query. Includes: full words (never truncated fragments), synonyms, official
      acronyms (IPC, EPA, PIB...), official operation names, descriptive terms about the content
      and 2-3 word combinations. Terms are matched against the operation NAME and also its
      DESCRIPTION. Always include each keyword separately in addition to the combinations.
      If omitted, the tool returns the complete catalog of available operations.

    WHAT IT RETURNS:
    A JSON string containing the following main fields:
    - usage_rules: The server's usage guide (same text as the 'ine://instructions' resource).
      Read it and follow it for the rest of the flow.
    - total_operations: Total number of INE catalog operations analyzed or matching.
    - queries: List of search terms used (if provided).
    - matches / filter_mode / truncated: Informative metadata about the text matching process.
    - operations: List of matching operation objects. Each element includes 'Id', 'Codigo',
      'Nombre', 'Descripcion' and the match details. If no queries, returns the full catalog.
    - Each operation also includes 'matched_terms' (all terms that matched),
      'matched_in_name' (terms found in the operation name) and 'matched_only_in_description'
      (terms found only thanks to the description). Name and description matches weigh the same.
      READ 'Descripcion' to decide which operation actually contains the requested breakdown
      (e.g. households by size by province) before moving to Step 2.
    - next_step: The recommended next step (Step 2: ine_select_multiple_tables).
    - On failure: 'error', 'status' and 'retryable' (see ERRORS below).

    SPECIAL RULE FOR POPULATION AND HOUSEHOLDS:
    - When the user's query is related to population or households data, search by default
      in the **Continuous Population Survey (ECP)** (note: housing is excluded from this default rule).
    - However, if there are doubts or ambiguities about which source best fits the request, present
      the most recent available alternatives to the user (such as the Municipal Register or Censuses) and let them decide
      what suits them best.

    OPERATING NOTES:
    - The tools do not score or rank natively by complex relevance: read the returned names and
      descriptions and choose the relevant operations yourself (e.g., unemployment=LFS/EPA,
      inflation=CPI/IPC, population=ECP, etc.).
    - The operation IDs and codes used in Step 2 must exist in this catalog.

    ERRORS:
    Every error has 'status' and 'retryable'. 'retryable': true means INE failed (rate limit,
    outage, timeout): it is NOT a lack of data; repeat the call once and, if it fails again, tell
    the user the INE API is temporarily unavailable."""

    try:
        all_operations = await _load_operations_catalog()

        if not all_operations:
            return _respond(_error(
                "unavailable",
                "The INE API returned an empty operations catalog (INE failure, not a lack of data).",
                retryable=True, next_step=UNRETRIED_NEXT_STEP,
            ))

        if not params.queries:
            res = filter_items(all_operations, None, limit=500)
            return _respond({
                "usage_rules": instruction_text,
                "total_operations": res["total_catalog"],
                "operations": res["items"],
                "next_step": STEP_2_NEXT,
            })

        # use_description=True: terms are also matched against the operation description.
        res = search_multiple(all_operations, params.queries, limit=100, use_description=True)
        return _respond({
            "usage_rules": instruction_text,
            "total_operations": res["total_catalog"],
            "queries": params.queries,
            "matches": res["matches"],
            "filter_mode": res["filter_mode"],
            "truncated": res["truncated"],
            "operations": res["items"],
            "next_step": STEP_2_NEXT,
        })

    except Exception as e:
        return _respond(describe_api_error(e))


# ---------------------------------------------------------------------------
# Tool 2: Select multiple tables per Operation in parallel
# ---------------------------------------------------------------------------

@mcp.tool(
    name="ine_select_multiple_tables",
    structured_output=False,
    annotations={
        "title": "Select multiple tables across INE operations in parallel",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ine_select_multiple_tables(params: SelectTableInput) -> str | CallToolResult:
    """
    STEP 2 of the recommended flow.

    WHEN TO USE IT:
    After identifying candidate operations in Step 1 (ine_select_operation), to retrieve available
    tables within each operation and select the most suitable ones based on query requirements
    (geographical breakdown, thematic scope, etc.).

    INPUT PARAMETERS (What it receives):
- params.operations (list[OperationTableFilter], required): List of requests per operation.
      IMPORTANT: group ALL candidate operations found in Step 1 inside this list to execute them
      in a SINGLE parallel call instead of consecutive separate calls.
      Each item contains:
- operation_id (str, required): ID or official code of the operation (e.g., '25' or 'IPC').
- queries (optional, list[str]): Search terms (synonyms, combinations, and individual keywords)
          to filter tables by name/code/periodicity.
- params.top_n (int, optional, default 100): Maximum number of tables to return per operation (1 to 500).
- params.geo (int, optional, default None): Geographical filter (1 = Regions/provinces, 0 = national, None = all).
      Warning: Avoid using it unless strictly necessary, as INE tagging may exclude valid tables.
- params.det (int, optional, default 0): Detail level of response (0 = basic, 1 = medium, 2 = maximum).

    WHAT IT RETURNS:
    A JSON string containing:
- total_operations_queried: Number of operations processed simultaneously.
- results_by_operation: List containing individual results for each queried operation:
  - operation_id: Identifier of the processed operation.
  - total_tables / matches / filter_mode / truncated: Filtering process metadata.
  - tables: List of matching table objects with their key fields ('Id', 'Nombre', etc.).
  - error / status / retryable: Set when the operation is unknown, has no tables or INE failed.
- next_step: The recommended next step (Step 3: ine_select_multiple_table_groups).

    OPERATING NOTES AND ADAPTIVE STRATEGY:
- Every 'operation_id' must exist in the INE operations catalog (as returned by Step 1);
      otherwise that item returns status 'invalid_input'.
- Simple queries: Select the most suitable table directly.
- Complex or ambiguous queries: When the request crosses sources or contains tables with similar names,
      simultaneously open the top 2 or 3 candidate tables in this same call to examine and contrast their
      structural variables in Step 3.
- If an operation returns no tables (status 'no_data'), do not retry it; assume the catalog lacks
      them in this format and try other operations. A 'retryable' error is an INE failure, not a lack of tables."""

    invalid: list = []
    skipped: list = []
    unique_operations: list = []
    seen: set = set()

    for filter_item in params.operations:
        op = OPERATIONS.resolve(filter_item.operation_id)
        if op is None:
            try:
                await _load_operations_catalog()
            except Exception as e:
                invalid.append(_api_error(e, operation_id=filter_item.operation_id))
                continue
            op = OPERATIONS.resolve(filter_item.operation_id)
        if op is None:
            invalid.append(_error(
                "invalid_input",
                (f"Operation '{filter_item.operation_id}' is not in the INE operations catalog. "
                 f"Use an 'Id' or 'Codigo' returned by ine_select_operation."),
                next_step="Step 1: Call ine_select_operation to identify the statistical operation (CPI, LFS, GDP...).",
                operation_id=filter_item.operation_id,
            ))
            continue
        op_id = op["id"]
        if op_id in seen:
            continue
        seen.add(op_id)
        if EMPTY_OPERATIONS.is_known_empty((op_id, params.geo, params.det)):
            skipped.append(_error(
                "no_data",
                (f"Operation {op_id} returned no tables a moment ago and was not queried again. "
                 f"Do not retry it now; try other operations."),
                operation_id=op_id,
            ))
            continue
        unique_operations.append((op_id, filter_item))

    if not unique_operations:
        if invalid:
            return _respond({
                "total_operations_queried": 0,
                "results_by_operation": skipped + invalid,
            })
        return _respond({
            **_error("no_data", "All provided operations returned no tables a moment ago. Do not retry them now.",
                     next_step=NOT_FOUND_NEXT_STEP),
            "results_by_operation": skipped,
        })

    query_params: dict = {}
    if params.geo is not None:
        query_params["geo"] = params.geo
    if params.det is not None:
        query_params["det"] = params.det

    async def _process_operation_table(op_id: str, filter_item: OperationTableFilter) -> dict:
        """Fetches and filters the tables of ONE operation; returns a result or an error dict."""
        try:
            all_tables = await ine_get_all_pages(
                f"TABLAS_OPERACION/{op_id}", query_params, ttl=CATALOG_TTL
            )
        except Exception as e:
            return _api_error(e, operation_id=op_id)

        if not all_tables:
            if params.geo is None:
                EMPTY_OPERATIONS.mark((op_id, params.geo, params.det))
                notice = f"No tables found for operation {op_id}. Operation discarded."
            else:
                notice = (f"No tables found for operation {op_id} with geo={params.geo}, "
                          f"det={params.det}. Repeat query WITHOUT 'geo' before discarding.")
            return _error("no_data", notice, next_step=NOT_FOUND_NEXT_STEP, operation_id=op_id)

        TABLES.register(op_id, all_tables)
        res = search(all_tables, filter_item.queries, limit=params.top_n)

        return {
            "operation_id": op_id,
            "queries": filter_item.queries,
            "total_tables": res["total_catalog"],
            "matches": res["matches"],
            "filter_mode": res["filter_mode"],
            "truncated": res["truncated"],
            "tables": res["items"],
        }

    try:
        tasks = [_process_operation_table(op_id, filter_item) for op_id, filter_item in unique_operations]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        clean_results = [
            res if not isinstance(res, Exception) else describe_api_error(res)
            for res in results
        ]
        clean_results.extend(skipped)
        clean_results.extend(invalid)

        return _respond({
            "total_operations_queried": len(unique_operations),
            "results_by_operation": clean_results,
            "next_step": STEP_3_NEXT,
        })

    except Exception as e:
        return _respond(describe_api_error(e))

# ---------------------------------------------------------------------------
# Tool 3: Groups / Variables of a Table (GRUPOS_TABLA)
# ---------------------------------------------------------------------------


@mcp.tool(
    name="ine_select_multiple_table_groups",
    structured_output=False,
    annotations={
        "title": "List or select groups/variables from an INE table",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ine_select_multiple_table_groups(params: SelectMultipleTableGroupsInput) -> str | CallToolResult:
    """
    STEP 3 of the recommended flow.

    WHEN TO USE IT:
    To concurrently retrieve and filter the variables or groups from multiple tables, determining
    which structural variables will act as filters based on the user's request.

    INPUT PARAMETERS (What it receives):
- params.requests (list[TableGroupFilterItem], required): List of combinations of tables and variable
      filtering queries to be resolved in parallel. Each item contains:
- table_id (str, required): Code of the table (e.g., '50913'), normally taken from Step 2.
- query_filter (str, optional): Literal text filter on the variable names (e.g., 'region').
          Normally omitted since tables have few variables and all are returned.
- top_n (int, optional, default 50): Maximum number of variables to return (1 to 50).

    WHAT IT RETURNS:
    A JSON string containing:
- total_requests: Total number of requests processed.
- results_by_table: List containing individual results for each queried table:
  - table_id: Code of the processed table.
  - query_filter: The applied text filter query.
  - total_variables / truncated: Metadata of the variables catalog.
  - selected_variables: List of selected variable objects (each variable's 'Id' serves as the 'group_id' for Step 4).
  - error / status / retryable: Set when the table is unknown to INE ('invalid_input') or INE failed ('retryable': true).
- next_step: The recommended next step (Step 4: ine_select_multiple_values).

    OPERATING NOTES:
- Use a table ID returned by 'ine_select_multiple_tables' (Step 2) or given by the user (you may start
      here if the user names the table). Only tables INE does not know are rejected: an existing table is
      accepted even if it does not match the question, so never make up or recall a table ID yourself.
- The 'Id' field of each returned variable is the 'group_id' required in Step 4."""

    async def _process_group_item(item: TableGroupFilterItem) -> dict:
        """Retrieves the variables/groups of ONE table (Step 3); returns a result or an error dict."""
        try:
            resp = await _table_groups(item.table_id)
        except Exception as e:
            if _http_status(e) == 404:
                return _unknown_table_error(item.table_id)
            return _api_error(e, table_id=item.table_id)

        if not resp:
            return _error("no_data", f"INE returned no variables for table '{item.table_id}'.",
                          next_step=NOT_FOUND_NEXT_STEP, table_id=item.table_id)

        res = filter_items(resp, item.query_filter, limit=item.top_n or 50)
        return {
            "table_id": item.table_id,
            "query_filter": item.query_filter,
            "total_variables": res["total_catalog"],
            "truncated": res["truncated"],
            "selected_variables": res["items"],
        }

    try:
        tasks = [_process_group_item(item) for item in params.requests]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        clean_results = [
            res if not isinstance(res, Exception) else describe_api_error(res)
            for res in results
        ]

        return _respond({
            "total_requests": len(params.requests),
            "results_by_table": clean_results,
            "next_step": STEP_4_NEXT,
        })
    except Exception as e:
        return _respond(describe_api_error(e))


# ---------------------------------------------------------------------------
# Tool 4: Extract values for multiple groups in parallel
# ---------------------------------------------------------------------------


@mcp.tool(
    name="ine_select_multiple_values",
    structured_output=False,
    annotations={
        "title": "Select values for multiple variables simultaneously",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ine_select_multiple_values(params: SelectMultipleValuesInput) -> str | CallToolResult:
    """
    STEP 4 of the recommended flow.

    WHEN TO USE IT:
    To retrieve the values of multiple groups/variables across multiple tables in parallel
    (without scoring: you choose by reading the names).

    INPUT PARAMETERS (What it receives):
- params.requests (list[TableValueFilterItem], required): List of combined requests for table, group,
      and value query to be resolved simultaneously in parallel (max 20 items). Each item contains:
- table_id (str, required): Code of the table (e.g., '59583'), normally taken from Step 2.
- group_id (str, required): ID of the table group or variable (e.g., '70'), taken from Step 3.
- queries (optional, list[str]): Terms to locate values by name (e.g., ['murcia', 'madrid'] or ['total', 'both sexes']).
          If the group has few values, omit it and choose yourself. Omit for all values.
- top_n (int, optional, default 50): Maximum number of values to return per group (1 to 300).
- params.det (int, optional): Accepted for compatibility, but the server ALWAYS requests det=0 here so value objects include the fields needed for safe tv construction (FK_Variable and Id).

    WHAT IT RETURNS:
    A JSON string containing:
- total_requests_processed: Total number of requests processed.
- results: List containing individual results for each queried table and group:
  - table_id / group_id / queries: Request context.
  - total_values / filter_mode / truncated: Catalog metadata.
  - selected_values: List of matching value objects. Each object contains 'Id' and 'FK_Variable'.
  - error / status / retryable: Set when the table or group is unknown ('invalid_input') or INE failed ('retryable': true).
- next_step: The recommended next step (Step 5: ine_select_multiple_table_data).

    OPERATING NOTES AND CRITICAL WARNINGS FOR 'tv' FILTERS:
- Use the 'Id' of a variable returned by 'ine_select_multiple_table_groups' (Step 3) as 'group_id'.
      If it is not a variable of the table, the item returns status 'invalid_input' saying so.
- Use 'ine_select_multiple_values' in a SINGLE CALL passing the list of requests.
- CRITICAL WARNING WHEN BUILDING 'tv' FILTERS: Each value returned in 'selected_values' must contain
      the fields 'FK_Variable' and 'Id'. The server requests det=0 and refuses to return a usable selection if either field is absent.
- The MANDATORY format for the 'tv' filter pair is 'FK_Variable:Id' (using the 'FK_Variable' returned
      inside the value object, NEVER the 'group_id'). Step 5 rejects malformed filters, and explains
      which pair is wrong when INE rejects one.
      Examples of correct 'tv' pairs (FK_Variable:Id):
- If for Murcia you get {"Id": 31, "FK_Variable": 115} -> The 'tv' pair is '115:31' (NOT '87779:31').
- If for Men you get {"Id": 452, "FK_Variable": 18} -> The 'tv' pair is '18:452'.
- If you want all values of variable 18 unfiltered -> '18:'"""

    async def _diagnose_values_failure(item: TableValueFilterItem, e: Exception) -> dict:
        """Explains a failed VALORES_GRUPOSTABLA call (INE answers 500 to unknown ids)."""
        context = {"table_id": item.table_id, "group_id": item.group_id}
        if _http_status(e) not in (400, 404, 500):
            return _api_error(e, **context)
        try:
            groups = await _table_groups(item.table_id)
        except Exception as ge:
            if _http_status(ge) == 404:
                return _unknown_table_error(item.table_id, group_id=item.group_id)
            return _api_error(e, **context)
        group_ids = {str(g.get("Id")) for g in groups if isinstance(g, dict)}
        if groups and str(item.group_id) not in group_ids:
            return _error(
                "invalid_input",
                (f"group_id '{item.group_id}' is not a variable of table '{item.table_id}' "
                 f"(its variables are: {', '.join(sorted(group_ids))}). Use the 'Id' of a variable "
                 f"returned by ine_select_multiple_table_groups."),
                next_step=STEP_3_NEXT, **context,
            )
        return _api_error(e, **context)

    async def _process_global_request(item: TableValueFilterItem):
        """Retrieves the values of ONE group of ONE table (Step 4); returns a result or an error dict."""
        context = {"table_id": item.table_id, "group_id": item.group_id}
        try:
            resp = await _group_values(item.table_id, item.group_id)
        except Exception as e:
            return await _diagnose_values_failure(item, e)

        if not resp:
            return {
                **_error("no_data",
                         f"INE returned no values for table '{item.table_id}' and group '{item.group_id}'.",
                         next_step=NOT_FOUND_NEXT_STEP, **context),
                "selected_values": [],
            }

        invalid = [
            val for val in resp
            if not isinstance(val, dict)
            or val.get("Id") is None
            or val.get("FK_Variable") is None
        ]
        if invalid:
            return {
                **_error(
                    "incomplete_response",
                    ("Cannot safely construct tv filters: the INE values response is missing "
                     "Id and/or FK_Variable even with det=0. Do not guess the identifiers; "
                     "report that the API did not provide the required fields."),
                    **context,
                ),
                "selected_values": [],
            }

        res = search(resp, item.queries, limit=item.top_n or 50)
        return {
            **context,
            "queries": item.queries,
            "total_values": res["total_catalog"],
            "filter_mode": res["filter_mode"],
            "truncated": res["truncated"],
            "selected_values": res["items"],
        }

    try:
        tasks = [_process_global_request(item) for item in params.requests]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        clean_results = [
            res if not isinstance(res, Exception) else describe_api_error(res)
            for res in results
        ]

        return _respond({
            "total_requests_processed": len(params.requests),
            "results": clean_results,
            "next_step": STEP_5_NEXT,
        })

    except Exception as e:
        return _respond(describe_api_error(e))


# ---------------------------------------------------------------------------
# Tool 5: Extract table data with filters (DATOS_TABLA)
# ---------------------------------------------------------------------------


@mcp.tool(
    name="ine_select_multiple_table_data",
    structured_output=False,
    annotations={
        "title": "Select data from multiple INE tables in parallel with filters",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)

async def ine_select_multiple_table_data(params: SelectMultipleTableDataInput) -> str | CallToolResult:
    """
    STEP 5 of the recommended flow.

    WHEN TO USE IT:
    To concurrently extract quantitative observations from multiple tables by applying 'tv' filters.

    INPUT PARAMETERS (What it receives):
- params.requests (list[TableDataFilterItem], required): List of combined requests for table and
      'tv' filters to be resolved simultaneously in parallel (max 20 items). Each item contains:
- table_id (str, required): Identification code of the table (e.g., '76150'), normally taken from Step 2.
- tv (list[str], required): List of filters in 'FK_Variable:Id' format (e.g., ['70:9009', '18:452']).
          Include all necessary filters derived from the query, incorporating multiple values independently if required.
- nult (int, optional): Number of latest periods to retrieve (e.g., 17). If both 'nult' and 'date' are indicated, 'nult' prevails.
- date (str, optional): Specific date range or concrete period in 'YYYYMMDD:YYYYMMDD' format.
- params.det (int, optional, default 2): Global detail level (0, 1, or 2).
- params.tip (str, optional, default "A"): Global result type: 'A' (friendly), 'M' (metadata), 'AM' (both).

    WHAT IT RETURNS:
    A JSON string containing:
- total_requests_processed: Total number of requests processed.
- response_reminder: Mandatory reminder to end the answer with INE's final message, with the sources in it.
- disclaimer: INE's final message ('es' original, 'en' translation) that must close every answer that uses the data, in the language of the user's question; '[FUENTES]' / '[SOURCES]' is a placeholder to replace with the sources.
- results: List containing individual results for each queried table:
  - table_id / applied_filters / applied_period: Query context and applied parameters.
  - source: Source object containing operation info (name & ID), table info (name, ID, and public URL), applied filters, and period.
          Table ID, URL, filters and period are always present; operation and table name are null when this server
          did not list the table in Step 2 (then cite by ID and URL, or use the names from Step 2; never invent them).
- total_observations: Number of data points across all returned series.
- results: Data payload returned by the INE API.
- error / status / retryable: Set when a filter is malformed or not valid for the table
          ('invalid_input'), when there is no data for the period ('no_data'), when the result is too
          large ('too_large') or when INE failed ('retryable': true).

    OPERATING NOTES AND CRITICAL RULES:
- Recommended: complete steps 3 and 4 for each table first (and 1-2 if you had to find the table), so every 'tv' pair comes from Step 4.
- Any table and filters are accepted if INE knows them, even when they do not match the user's question:
      the server cannot check that. Before answering, verify that the unit and series names in the data match
      the question (e.g. 'Hogares' vs. 'Personas'); if not, the table is wrong: tell the user (if they gave it) or go back to Step 2.
- CRITICAL RULE FOR 'tv': Always use the 'FK_Variable' returned inside the selected value object (NEVER the 'group_id').
      Malformed filters are rejected without calling INE; if INE rejects a filter, the error names the wrong pair.
- Period default: If neither 'nult' nor 'date' is specified, the server automatically applies nult=1 (most recent data available).
- Oversized results include series and observation counts and a sample of series names instead of the data. Retry a batch item on its own or narrow its filters or period.
- 'retryable': true means INE failed, NOT that the data does not exist: repeat the call once, then report that the INE API is unavailable.
- MANDATORY FINAL MESSAGE: ALWAYS end the answer with the 'disclaimer' message, in the language of the user's question:
      the 'es' or 'en' text verbatim, or a faithful translation of the 'es' text for any other language. Write it as a Markdown
      blockquote (a line with only '>' after the bullets) and replace '[FUENTES]' / '[SOURCES]' (never write it) with one bullet per table from its 'source':
      operation (name and ID), table (name, ID and URL) and filters by value names, without tv codes or period."""

    # The size limit applies to the whole call, so it is split between its requests.
    data_budget = MAX_DATA_CHARS // len(params.requests)

    async def _diagnose_data_failure(item: TableDataFilterItem, e: Exception) -> dict:
        """Explains a failed DATOS_TABLA call using the table's metadata (INE answers 500 to bad filters)."""
        context = {"table_id": item.table_id, "applied_filters": item.tv}
        if _http_status(e) not in (400, 404, 500):
            return _api_error(e, **context)
        try:
            groups = await _table_groups(item.table_id)
            group_ids = [str(g["Id"]) for g in groups if isinstance(g, dict) and g.get("Id") is not None]
            value_lists = await asyncio.gather(*(_group_values(item.table_id, gid) for gid in group_ids))
        except Exception as me:
            if _http_status(me) == 404:
                return _unknown_table_error(item.table_id, applied_filters=item.tv)
            return _api_error(e, **context)
        values = [v for vals in value_lists for v in vals if isinstance(v, dict)]
        problem = diagnose_tv(item.table_id, item.tv, set(group_ids), values) if values else None
        if problem:
            return _error("invalid_input", problem, next_step=STEP_4_NEXT, **context)
        return _api_error(e, **context)

    async def _process_data_request(item: TableDataFilterItem):
        """Validates and runs the data request of ONE table (Step 5); returns a result or an error dict."""
        context = {"table_id": item.table_id, "applied_filters": item.tv}
        tv_error = check_tv_format(item.tv)
        if tv_error:
            return _error("invalid_input", tv_error, next_step=STEP_4_NEXT, **context)

        nult, date_str, notice = item.nult, item.date, None
        if nult is not None and date_str is not None:
            notice = "Both 'nult' and 'date' specified; applied 'nult' and ignored 'date'."
            date_str = None
        if nult is None and date_str is None:
            nult = 1
            period = "latest available data (nult=1 applied automatically: no period indicated)"
        elif nult is not None:
            period = f"latest {nult} period(s) (nult={nult})"
        else:
            period = f"date={date_str}"

        query_params: list[tuple[str, str]] = [("tv", f.strip()) for f in item.tv]
        if nult is not None:
            query_params.append(("nult", str(nult)))
        else:
            query_params.extend(("date", d) for d in date_str.split(","))
        if params.det is not None:
            query_params.append(("det", str(params.det)))
        if params.tip is not None:
            query_params.append(("tip", params.tip))

        try:
            resp = await ine_get(f"DATOS_TABLA/{item.table_id}", query_params)
        except Exception as e:
            return await _diagnose_data_failure(item, e)

        if not resp:
            return _error(
                "no_data",
                f"No data obtained for table '{item.table_id}' with specified filters.",
                next_step=NOT_FOUND_NEXT_STEP, **context,
            )

        # Too large requests come back as HTTP 200 with only a 'status' message
        # (e.g. "No puede mostrarse por restricciones de volumen").
        status_message = _ine_status_message(resp)
        if status_message is not None:
            return _error(
                "too_large",
                f"The INE API did not return data: '{status_message}'.",
                next_step=("The request is probably too large. Repeat it with more specific 'tv' filters "
                           "(one value per variable from Step 4) or fewer periods ('nult')."),
                **context,
            )

        # DATOS_TABLA returns a list of series, each with its own 'Data' list.
        # A series without data in the requested period comes with an empty 'Data'.
        series = resp if isinstance(resp, list) else [resp]
        total_observations = sum(len(s.get("Data") or []) for s in series if isinstance(s, dict))

        size = len(json.dumps(resp, ensure_ascii=False, indent=2))
        if size > data_budget:
            return {
                **_error(
                    "too_large",
                    (f"Result too large, data not returned: {len(series)} series and "
                     f"{total_observations:,} observations ({size:,} characters, limit {data_budget:,})."),
                    next_step=("Add 'tv' filters for variables the user did not ask to break down, "
                               "or use a smaller 'nult' or a shorter 'date' range."),
                    **context,
                ),
                "applied_period": period,
                "series_sample": [s.get("Nombre") for s in series[:10] if isinstance(s, dict)],
            }

        if not total_observations:
            return {
                **_error(
                    "no_data",
                    f"The INE API returned {len(series)} series but no data points for the requested period.",
                    next_step=("Repeat the request with more periods (a larger 'nult', e.g. 10) or another "
                               "'date' range: some series have no data in the latest periods. If they are "
                               "still empty, try other tables."),
                    **context,
                ),
                "applied_period": period,
            }

        result = {
            "table_id": item.table_id,
            "source": build_source(item.table_id, item.tv, period, TABLES, OPERATIONS),
            "applied_filters": item.tv,
            "applied_period": period,
            "total_observations": total_observations,
            "results": resp,
        }
        if notice:
            result["notice"] = notice
        return result

    try:
        tasks = [_process_data_request(item) for item in params.requests]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        clean_results = [
            res if not isinstance(res, Exception) else describe_api_error(res)
            for res in results
        ]

        return _respond({
            "total_requests_processed": len(params.requests),
            "response_reminder": ("ALWAYS end your answer with the 'disclaimer' message in the language of the user's "
                                  "question: the 'es' or 'en' text verbatim, or a faithful translation of the 'es' text for "
                                  "any other language, as a Markdown blockquote with a line holding only '>' after the bullets. Replace the placeholder '[FUENTES]' / '[SOURCES]' "
                                  "(never write it) with one bullet per table: operation (name and ID), table (name, "
                                  "ID and URL) and filters by the names of the selected values, without tv codes or "
                                  "period (state the period in the answer)."),
            "disclaimer": {"es": INE_DISCLAIMER, "en": INE_DISCLAIMER_EN},
            "results": clean_results,
        })

    except Exception as e:
        return _respond(describe_api_error(e))
