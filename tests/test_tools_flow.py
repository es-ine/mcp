"""End-to-end tests of the five-step flow through the real tool functions.

No network is used: ``ine_get`` and ``ine_get_all_pages`` (as imported by
``ine_mcp.tools``) are replaced by a fake INE API serving small canned data.
Module-level state (operations and tables catalogs, empty-operations registry)
is replaced with fresh instances for every test.

The fake reproduces how the real INE API reacts to bad identifiers: HTTP 404
for an unknown table and HTTP 500 for an unknown variable, value or 'tv' pair.
"""

import asyncio
import json

import httpx
import pytest
from mcp.types import CallToolResult

from ine_mcp import tools
from ine_mcp.client import RETRY_NEXT_STEP
from ine_mcp.models import (
    SelectMultipleTableDataInput,
    SelectMultipleTableGroupsInput,
    SelectMultipleValuesInput,
    SelectOperationInput,
    SelectTableInput,
)
from ine_mcp.state import EmptyOperationsRegistry, OperationsCatalog, TablesCatalog

OPERATIONS = [
    {"Id": 293, "Codigo": "EPA", "Nombre": "Encuesta de Población Activa (EPA)",
     "Descripcion": "Unemployment and employment by sex and province"},
    {"Id": 25, "Codigo": "IPC", "Nombre": "Índice de Precios de Consumo (IPC)",
     "Descripcion": "Consumer prices"},
]
TABLES = {"293": [{"Id": 4247, "Nombre": "Tasa de paro por sexo y comunidad autónoma"}]}
GROUPS = {"4247": [{"Id": 70, "Nombre": "Sexo"}, {"Id": 115, "Nombre": "Comunidades autónomas"}]}
VALUES = {
    ("4247", "70"): [{"Id": 1, "FK_Variable": 3, "Nombre": "Hombres"},
                     {"Id": 2, "FK_Variable": 3, "Nombre": "Mujeres"}],
    ("4247", "115"): [{"Id": 31, "FK_Variable": 115, "Nombre": "Murcia, Región de"}],
}
# DATOS_TABLA returns a list of series, each with its own 'Data' list.
DATA = [{"COD": "EPA1", "Data": [{"Fecha": 1700000000000, "Valor": 12.3},
                                 {"Fecha": 1690000000000, "Valor": 12.1}]}]


def http_error(code):
    request = httpx.Request("GET", "https://servicios.ine.es")
    return httpx.HTTPStatusError("error", request=request, response=httpx.Response(code, request=request))


class FakeIne:
    """Fake INE API: records every call and serves the canned data above."""

    def __init__(self):
        self.calls = []
        self.data_error = None      # exception raised by DATOS_TABLA, if set

    async def get_all_pages(self, endpoint, params=None, ttl=None):
        self.calls.append((endpoint, params))
        if endpoint == "OPERACIONES_DISPONIBLES":
            return OPERATIONS
        if endpoint.startswith("TABLAS_OPERACION/"):
            return TABLES.get(endpoint.split("/")[1], [])
        raise AssertionError(f"unexpected endpoint {endpoint}")

    async def get(self, endpoint, params=None, retries=3, ttl=0):
        self.calls.append((endpoint, params))
        parts = endpoint.split("/")
        if parts[0] == "GRUPOS_TABLA":
            if parts[1] not in GROUPS:
                raise http_error(404)
            return GROUPS[parts[1]]
        if parts[0] == "VALORES_GRUPOSTABLA":
            if (parts[1], parts[2]) not in VALUES:
                raise http_error(500)
            return VALUES[(parts[1], parts[2])]
        if parts[0] == "DATOS_TABLA":
            if self.data_error is not None:
                raise self.data_error
            if parts[1] not in GROUPS:
                raise http_error(404)
            pairs = {(str(v["FK_Variable"]), str(v["Id"]))
                     for (t, _), vals in VALUES.items() if t == parts[1] for v in vals}
            fks = {fk for fk, _ in pairs}
            for key, value in params:
                if key == "tv":
                    fk, _, vid = value.partition(":")
                    if fk not in fks or (vid and (fk, vid) not in pairs):
                        raise http_error(500)
            return DATA
        raise AssertionError(f"unexpected endpoint {endpoint}")

    def endpoints(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def ine(monkeypatch):
    fake = FakeIne()
    monkeypatch.setattr(tools, "ine_get", fake.get)
    monkeypatch.setattr(tools, "ine_get_all_pages", fake.get_all_pages)
    monkeypatch.setattr(tools, "OPERATIONS", OperationsCatalog())
    monkeypatch.setattr(tools, "TABLES", TablesCatalog())
    monkeypatch.setattr(tools, "EMPTY_OPERATIONS", EmptyOperationsRegistry())
    return fake


def run_raw(coro):
    """Runs a tool and returns (payload, is_error) as the MCP client would see them."""
    result = asyncio.run(coro)
    if isinstance(result, CallToolResult):
        return json.loads(result.content[0].text), bool(result.is_error)
    return json.loads(result), False


def run(coro):
    return run_raw(coro)[0]


def step1(queries=("paro", "unemployment")):
    return run(tools.ine_select_operation(SelectOperationInput(queries=list(queries))))


def step2(op="293"):
    return run(tools.ine_select_multiple_tables(
        SelectTableInput(operations=[{"operation_id": op}])))


def step3(table="4247"):
    return run(tools.ine_select_multiple_table_groups(
        SelectMultipleTableGroupsInput(requests=[{"table_id": table}])))


def step4(table="4247", group="70"):
    return run(tools.ine_select_multiple_values(
        SelectMultipleValuesInput(requests=[{"table_id": table, "group_id": group}])))


def step5(tv, table="4247", **period):
    return run(tools.ine_select_multiple_table_data(
        SelectMultipleTableDataInput(requests=[{"table_id": table, "tv": tv, **period}])))


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

def test_full_flow_returns_data_with_source(ine):
    ops = step1()
    assert [o["Id"] for o in ops["operations"]] == [293]
    assert "Step 2" in ops["next_step"]

    tables = step2()["results_by_operation"][0]
    assert tables["tables"][0]["Id"] == 4247

    assert [v["Id"] for v in step3()["results_by_table"][0]["selected_variables"]] == [70, 115]

    values = step4()["results"][0]["selected_values"]
    assert {(v["FK_Variable"], v["Id"]) for v in values} == {(3, 1), (3, 2)}

    result = step5(["3:1"])["results"][0]
    assert result["results"] == DATA
    assert result["total_observations"] == 2
    source = result["source"]
    assert source["operation"] == {"id": "293", "name": "Encuesta de Población Activa (EPA)"}
    assert source["table"]["url"] == "https://www.ine.es/jaxiT3/Tabla.htm?t=4247"
    assert source["applied_filters"] == ["3:1"]


def test_data_response_always_carries_the_ine_final_message(ine):
    from ine_mcp.config import INE_DISCLAIMER, INE_DISCLAIMER_EN
    response = step5(["3:1"])
    assert response["disclaimer"] == {"es": INE_DISCLAIMER, "en": INE_DISCLAIMER_EN}
    assert "language of the user's question" in response["response_reminder"]
    assert INE_DISCLAIMER.splitlines() == [
        "Esta respuesta contiene datos oficiales del INE, puede comprobarlos en:",
        "[FUENTES]",
        "El INE no puede garantizar que estos datos respondan exactamente a su pregunta, ni se hace "
        "responsable de los comentarios o conclusiones añadidos por el agente de IA que está utilizando.",
    ]
    assert len(INE_DISCLAIMER_EN.splitlines()) == 3
    assert "disclaimer" in response["response_reminder"]
    assert "[FUENTES]" in response["response_reminder"]


# ---------------------------------------------------------------------------
# MCP result shape: isError (issue #12) and no duplicated structured content (issue #11)
# ---------------------------------------------------------------------------

def test_successful_call_is_not_an_error(ine):
    payload, is_error = run_raw(tools.ine_select_multiple_table_data(
        SelectMultipleTableDataInput(requests=[{"table_id": "4247", "tv": ["3:1"]}])))
    assert is_error is False and "error" not in payload["results"][0]


def test_single_error_is_flagged_with_is_error(ine, monkeypatch):
    async def down(*args, **kwargs):
        raise http_error(503)
    monkeypatch.setattr(tools, "ine_get_all_pages", down)
    payload, is_error = run_raw(tools.ine_select_operation(SelectOperationInput(queries=["paro"])))
    assert is_error is True
    assert (payload["status"], payload["retryable"]) == ("unavailable", True)


def test_batch_where_every_request_fails_is_flagged_with_is_error(ine):
    payload, is_error = run_raw(tools.ine_select_multiple_table_data(
        SelectMultipleTableDataInput(requests=[{"table_id": "4247", "tv": ["bad"]},
                                               {"table_id": "4247", "tv": [":1"]}])))
    assert is_error is True
    assert all("error" in r for r in payload["results"])


def test_batch_with_one_valid_request_is_a_normal_result(ine):
    payload, is_error = run_raw(tools.ine_select_multiple_table_data(
        SelectMultipleTableDataInput(requests=[{"table_id": "4247", "tv": ["3:1"]},
                                               {"table_id": "4247", "tv": ["bad"]}])))
    assert is_error is False
    assert "error" not in payload["results"][0] and "error" in payload["results"][1]


def test_tools_publish_no_output_schema_and_answer_compact_json(ine):
    listed = asyncio.run(tools.mcp.list_tools())
    assert listed and all(getattr(t, "output_schema", None) is None for t in listed)
    text = asyncio.run(tools.ine_select_operation(SelectOperationInput(queries=["paro"])))
    assert isinstance(text, str) and "\n" not in text and ", " not in text[:50]


def test_operation_can_be_resolved_by_code_in_step_2(ine):
    step1()
    result = step2(op="epa")["results_by_operation"][0]
    assert result["operation_id"] == "293"


def test_default_period_is_latest_observation(ine):
    step1(); step2(); step3(); step4()
    result = step5(["3:1"])["results"][0]
    assert "nult=1" in result["applied_period"]
    data_call = [c for c in ine.calls if c[0].startswith("DATOS_TABLA")][-1]
    assert ("nult", "1") in data_call[1] and ("tv", "3:1") in data_call[1]
    
def test_several_dates_are_sent_as_repeated_date_parameters(ine):
    step1(); step2(); step3(); step4()
    step5(["3:1"], date="20240101,20250101:20251231")
    data_call = [c for c in ine.calls if c[0].startswith("DATOS_TABLA")][-1]
    assert [p for p in data_call[1] if p[0] == "date"] == [
        ("date", "20240101"), ("date", "20250101:20251231")]


def test_nult_wins_over_date_and_a_notice_is_returned(ine):
    step1(); step2(); step3(); step4()
    result = step5(["3:1"], nult=4, date="20240101:20241231")["results"][0]
    assert "nult=4" in result["applied_period"]
    assert "ignored 'date'" in result["notice"]
    data_call = [c for c in ine.calls if c[0].startswith("DATOS_TABLA")][-1]
    assert not any(p[0] == "date" for p in data_call[1])


def test_period_without_data_is_reported_as_no_data(ine, monkeypatch):
    # The INE API returns the series with an empty 'Data' list.
    monkeypatch.setitem(globals(), "DATA", [{"COD": "EPA1", "Data": []}])
    step1(); step2(); step3(); step4()
    result = step5(["3:1"], date="20990101:20991231")["results"][0]
    assert "no data points" in result["error"]
    assert (result["status"], result["retryable"]) == ("no_data", False)
    assert "nult" in result["next_step"]


def test_volume_restriction_is_reported_as_an_error(ine, monkeypatch):
    # Too large requests come back as HTTP 200 with only a 'status' message.
    monkeypatch.setitem(globals(), "DATA", {"status": "No puede mostrarse por restricciones de volumen"})
    step1(); step2(); step3(); step4()
    result = step5(["3:1"])["results"][0]
    assert "restricciones de volumen" in result["error"]
    assert result["status"] == "too_large"
    assert "tv" in result["next_step"]


# ---------------------------------------------------------------------------
# No enforced order: every tool works on its own (issue #2)
# ---------------------------------------------------------------------------

def test_steps_work_without_the_previous_ones(ine):
    """A client may call any step directly: nothing is remembered between calls."""
    assert step3()["results_by_table"][0]["selected_variables"]
    assert step4()["results"][0]["selected_values"]
    result = step5(["3:1"])["results"][0]
    assert result["results"] == DATA


def test_data_from_a_table_never_listed_keeps_the_public_url(ine):
    # E.g. another replica served steps 1-4, or the client reused a known table id.
    source = step5(["3:1"])["results"][0]["source"]
    assert source["table"]["url"] == "https://www.ine.es/jaxiT3/Tabla.htm?t=4247"
    assert source["table"]["name"] is None


def test_clients_do_not_affect_each_other(ine, monkeypatch):
    """What one client queried neither unlocks nor blocks anything for another."""
    step1(); step2()
    monkeypatch.setattr(tools, "TABLES", TablesCatalog())   # a different replica
    assert step3()["results_by_table"][0]["selected_variables"]


# ---------------------------------------------------------------------------
# Invalid identifiers: explained, never retryable
# ---------------------------------------------------------------------------

def assert_invalid(result, text):
    assert result["status"] == "invalid_input"
    assert result["retryable"] is False
    assert text in result["error"]


def test_step_2_rejects_unknown_operation(ine):
    step1()
    assert_invalid(step2(op="NOPE")["results_by_operation"][0], "not in the INE operations catalog")


def test_step_3_reports_unknown_table(ine):
    assert_invalid(step3(table="999")["results_by_table"][0], "does not know table '999'")


def test_step_4_reports_group_that_is_not_a_variable_of_the_table(ine):
    result = step4(group="999")["results"][0]
    assert_invalid(result, "is not a variable of table '4247'")
    assert "115, 70" in result["error"]


@pytest.mark.parametrize("bad_tv", ["not-a-filter", "3", ":1"])
def test_step_5_rejects_malformed_filters_without_calling_the_api(ine, bad_tv):
    assert_invalid(step5([bad_tv])["results"][0], "does not match format")
    assert not any(e.startswith("DATOS_TABLA") for e in ine.endpoints())


@pytest.mark.parametrize("bad_tv,text", [
    ("70:1", "instead of 'FK_Variable'"),
    ("9:1", "is not a variable of table 4247"),
    ("3:99", "value '99' does not exist"),
])
def test_step_5_explains_filters_rejected_by_ine(ine, bad_tv, text):
    """INE answers 500 to a wrong pair; the server diagnoses it instead of reporting an outage."""
    result = step5([bad_tv])["results"][0]
    assert_invalid(result, text)
    assert "Step 4" in result["next_step"]


def test_step_5_reports_unknown_table(ine):
    assert_invalid(step5(["3:1"], table="999")["results"][0], "does not know table '999'")


# ---------------------------------------------------------------------------
# INE failures: retryable, never presented as "no data"
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("exc,status", [
    (http_error(429), "rate_limited"),
    (http_error(503), "unavailable"),
    (httpx.ReadTimeout("slow"), "timeout"),
    (httpx.ConnectError("down"), "unavailable"),
])
def test_step_5_ine_failures_are_retryable(ine, exc, status):
    ine.data_error = exc
    result = step5(["3:1"])["results"][0]
    assert (result["status"], result["retryable"]) == (status, True)
    assert result["next_step"] == RETRY_NEXT_STEP
    assert "I cannot find the information" not in json.dumps(result)


def test_step_5_500_with_valid_filters_is_an_ine_failure(ine):
    ine.data_error = http_error(500)
    result = step5(["3:1"])["results"][0]
    assert (result["status"], result["retryable"]) == ("upstream_error", True)


def test_step_1_empty_catalog_is_an_ine_failure(ine, monkeypatch):
    async def empty(*args, **kwargs):
        return []
    monkeypatch.setattr(tools, "ine_get_all_pages", empty)
    result = step1()
    assert (result["status"], result["retryable"]) == ("unavailable", True)


def test_step_1_outage_is_retryable(ine, monkeypatch):
    async def down(*args, **kwargs):
        raise http_error(503)
    monkeypatch.setattr(tools, "ine_get_all_pages", down)
    result = step1()
    assert (result["status"], result["retryable"]) == ("unavailable", True)


def test_step_2_catalog_outage_is_not_reported_as_unknown_operation(ine, monkeypatch):
    async def down(*args, **kwargs):
        raise http_error(503)
    monkeypatch.setattr(tools, "ine_get_all_pages", down)
    result = step2(op="EPA")["results_by_operation"][0]
    assert (result["status"], result["retryable"]) == ("unavailable", True)


# ---------------------------------------------------------------------------
# Result size limit
# ---------------------------------------------------------------------------

def test_too_large_result_returns_a_summary_instead_of_the_data(ine, monkeypatch):
    big = [{"Nombre": f"Serie {i}", "Data": [{"Fecha": 1700000000000, "Valor": 1.0}] * 3}
           for i in range(20)]
    monkeypatch.setitem(globals(), "DATA", big)
    monkeypatch.setattr(tools, "MAX_DATA_CHARS", 500)
    step1(); step2(); step3(); step4()
    result = step5(["3:"], nult=3)["results"][0]
    assert "results" not in result
    assert result["status"] == "too_large"
    assert "20 series and 60 observations" in result["error"]
    assert result["series_sample"] == [f"Serie {i}" for i in range(10)]
    assert "tv" in result["next_step"] and "nult" in result["next_step"]


def test_size_limit_is_shared_between_the_requests_of_one_call(ine, monkeypatch):
    size = len(json.dumps(DATA, ensure_ascii=False, indent=2))
    monkeypatch.setattr(tools, "MAX_DATA_CHARS", 2 * size - 1)  # enough for one request, not two
    step1(); step2(); step3(); step4()
    one = step5(["3:1"])["results"][0]
    assert one["results"] == DATA
    two = run(tools.ine_select_multiple_table_data(SelectMultipleTableDataInput(
        requests=[{"table_id": "4247", "tv": ["3:1"]}, {"table_id": "4247", "tv": ["3:2"]}])))
    assert all("too large" in r["error"] for r in two["results"])
