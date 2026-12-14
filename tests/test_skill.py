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
"""Checks the optional Agent Skill in skills/workflow.

The server instructions (Resources/ine_mcp_instructions.md) are the source of
truth. These tests check that the skill follows the Agent Skills format
(https://agentskills.io/specification) and does not drift from the
instructions or from what the server actually returns.
"""

import json
import re
from pathlib import Path

import httpx

from ine_mcp.client import describe_api_error
from ine_mcp.config import INE_DISCLAIMER, INE_DISCLAIMER_EN

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "workflow"
SKILL = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
INSTRUCTIONS = (ROOT / "Resources" / "ine_mcp_instructions.md").read_text(encoding="utf-8")

TOOLS = [
    "ine_select_operation",
    "ine_select_multiple_tables",
    "ine_select_multiple_table_groups",
    "ine_select_multiple_values",
    "ine_select_multiple_table_data",
]


def frontmatter() -> tuple[dict, str]:
    """Parses the YAML frontmatter (simple keys and folded '>' blocks) and returns it with the body."""
    match = re.match(r"^---\n(.*?)\n---\n(.*)$", SKILL, re.S)
    assert match, "SKILL.md must start with a YAML frontmatter block"
    fields: dict = {}
    key = None
    for line in match.group(1).splitlines():
        top = re.match(r"^([A-Za-z][\w-]*):\s*(.*)$", line)
        if top:
            key, value = top.group(1), top.group(2).strip()
            fields[key] = "" if value in (">", "|") else value
        elif key and line.startswith(" "):
            fields[key] = (fields[key] + " " + line.strip()).strip()
    return fields, match.group(2)


# ---------------------------------------------------------------------------
# Agent Skills format
# ---------------------------------------------------------------------------

def test_skill_frontmatter_follows_the_specification():
    fields, body = frontmatter()
    assert set(fields) <= {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
    name = fields["name"]
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) and len(name) <= 64
    assert name == SKILL_DIR.name, "name must match the parent directory"
    assert 1 <= len(fields["description"]) <= 1024
    assert len(fields.get("compatibility", "x")) <= 500
    assert body.count("\n") < 500, "keep SKILL.md under 500 lines"


def test_skill_description_says_what_it_does_and_when_to_use_it():
    description = frontmatter()[0]["description"]
    assert "INE" in description and "Use it FIRST" in description


# ---------------------------------------------------------------------------
# No drift from the instructions and the server
# ---------------------------------------------------------------------------

def test_both_texts_list_the_five_tools_in_the_same_order():
    for text in (SKILL, INSTRUCTIONS):
        positions = [text.index(f"`{tool}`") for tool in TOOLS]
        assert positions == sorted(positions)


def test_both_texts_carry_the_exact_disclaimer_in_spanish_and_english():
    for text in (SKILL, INSTRUCTIONS):
        assert INE_DISCLAIMER in text
        assert INE_DISCLAIMER_EN in text
        assert "language of the user's question" in text


def test_both_texts_name_every_retryable_status_the_server_returns():
    request = httpx.Request("GET", "https://servicios.ine.es")
    errors = [httpx.HTTPStatusError("e", request=request, response=httpx.Response(code, request=request))
              for code in (429, 500, 503)]
    errors += [httpx.ReadTimeout("t"), httpx.ConnectError("c"), json.JSONDecodeError("j", "d", 0)]
    retryable = {describe_api_error(e)["status"] for e in errors}
    assert retryable == {"rate_limited", "upstream_error", "unavailable", "timeout", "invalid_response"}
    for status in retryable:
        assert f"`{status}`" in SKILL and f"`{status}`" in INSTRUCTIONS


def test_both_texts_share_the_key_rules():
    for rule in ("FK_Variable:Id", "nult=1", "I cannot find the information in the INE API.",
                 "`invalid_input`", "`no_data`", "`too_large`"):
        assert rule in SKILL, rule
        assert rule in INSTRUCTIONS, rule
