---
name: workflow
description: >
  Workflow for retrieving official statistics of Spain from the INE (Instituto Nacional de
  Estadística) with the INE MCP tools: find the operation and table, build the 'tv' filters,
  extract the data, handle errors, and end with INE's final message citing the sources. Use it FIRST
  whenever the user asks for official statistics or quantitative data about Spain (population,
  households, unemployment/EPA, inflation/CPI/IPC, GDP, wages, housing, tourism, births, deaths,
  companies, etc.) at national, regional (comunidad autónoma), provincial or municipal level,
  even if the INE is not named, and BEFORE web search or memory.
license: EUPL-1.2
compatibility: Requires the INE MCP server (ine-mcp) connected to the agent, and network access to the INE API.
---

# INE MCP Workflow (`SKILL.md`)

Use the INE MCP tools to retrieve official data from Spain's *Instituto Nacional de Estadística* (INE). Never invent figures or fall back to web search/memory for official INE statistics unless the INE tools cannot provide them after following the workflow.

## Recommended 5-Step Workflow

Call the five tools in this order. The server does not enforce it: every tool accepts any identifiers, in any order. It only rejects identifiers that are malformed or that INE does not know (`invalid_input`, naming the wrong one). Steps 1 and 2 are what match the question with the right table when you have to find it yourself.

Where to start depends on what the user gives you:
- Only a question → Step 1.
- An operation (ID or code, e.g. `EPA`, `IPC`) → you may start at Step 2.
- A table ID or `jaxiT3/Tabla.htm?t=` URL → you may start at Step 3.

Never make up or recall an identifier yourself: use identifiers given by the user or returned by the tools. Before answering, always check that the unit and series names in the data match the question (e.g. *Hogares* vs. *Personas*).

1. **`ine_select_operation`**
   - Pass rich search terms in `queries` (synonyms, official acronyms like `EPA`, `IPC`, `PIB`, operation names, individual keywords, and 2–3 word combinations; up to 15 terms). Read both `Nombre` and `Descripcion` to pick relevant operations.
   - For population or households (excluding housing), prioritize the Continuous Population Survey (*ECP*) by default; if ambiguous across sources (e.g., *Padrón* vs. censuses), present the main alternatives to the user.

2. **`ine_select_multiple_tables`**
   - Pass ALL candidate operations from Step 1 in a **single** call (`params.operations`).
   - Every `operation_id` must exist in the INE operations catalog (otherwise `invalid_input`). Avoid `geo` unless strictly needed, as it may exclude valid tables. Do not retry operations that return no tables.

3. **`ine_select_multiple_table_groups`**
   - Retrieve variables/groups for candidate tables selected in Step 2 (`params.requests` with `table_id`).
   - Use `table_id` values returned by Step 2. Each returned variable's `Id` is the `group_id` needed in Step 4.

4. **`ine_select_multiple_values`**
   - Call in a **single** parallel batch (`params.requests`) using `table_id` (from Step 2) and `group_id` (from Step 3).
   - The server queries with `det=0` so each value object includes `Id` and `FK_Variable`.

5. **`ine_select_multiple_table_data`**
   - Extract observations for each table (`params.requests`) once Steps 3–4 are done for that `table_id` (and Steps 1–2 if you had to find the table).
   - Build every `table_id` and filter identifier from the prior steps for that table; never from memory.

## Filter Format (`tv`)

- Format every `tv` entry strictly as **`FK_Variable:Id`** using the `FK_Variable` and `Id` fields returned inside the value objects in Step 4—**never** use `group_id` as the left-hand side.
- Use `FK_Variable:` (empty right side) only when requesting all values of that variable unfiltered.
- Pass multiple filter pairs as separate items in the `tv` list (e.g., `["70:9009", "18:452"]`). Malformed pairs are rejected before INE is called; pairs INE rejects come back as `invalid_input`, naming the wrong pair (for example, a `group_id` used instead of `FK_Variable`).

## Period Parameters (`nult` and `date`)

- **Default:** If neither `nult` nor `date` is set, the server automatically applies `nult=1` (latest available period).
- **`nult`:** Integer number of most recent periods to retrieve (e.g., `1`, `12`, `17`). If both `nult` and `date` are provided, `nult` takes precedence and `date` is ignored.
- **`date`:** Specific period or range in `YYYYMMDD:YYYYMMDD` format. To request **multiple dates/ranges**, pass them as a **comma-separated string** (e.g., `"20240101:20240331,20250101:20250331"` or comma-separated date tokens), as `ine_select_multiple_table_data` splits `date` on `","` into repeated `date` query parameters.

## Errors: INE Failure vs. No Data

Every error has `status` and `retryable`. Read them before answering:
- **`retryable: true`** (`rate_limited`, `unavailable`, `timeout`, `upstream_error`, `invalid_response`): INE failed; it is **not** a lack of data. Repeat the same call once; if it fails again, tell the user the INE API is temporarily unavailable. Never answer `I cannot find the information in the INE API.` for these errors, and never fall back to other sources.
- **`invalid_input`, `not_found`, `bad_request`**: the request is wrong. Fix it with the step named in `next_step`.
- **`no_data`**: INE answered but has nothing for that request. Try other operations or tables (see below).
- **`too_large`**: narrow the request (more `tv` filters, fewer periods).

## Mandatory Final Message

End EVERY answer that uses INE data with INE's final message, **in the language of the user's question** (it is also returned in the `disclaimer` field of Step 5). Write it as a Markdown blockquote (every line starts with `> `), so it stands out in a grey box. After the last bullet, leave a line with only `>`: without it, Markdown joins the closing sentence to the last bullet. Replace the placeholder `[FUENTES]` / `[SOURCES]` (never write the placeholder itself) with one bullet per table, built from the `source` metadata of Step 5:

```text
> Esta respuesta contiene datos oficiales del INE, puede comprobarlos en:
>
> - **Operation name** (ID) · [Table name](https://www.ine.es/jaxiT3/Tabla.htm?t={table_id}) (ID) · Filters: names of the selected values
>
> El INE no puede garantizar que estos datos respondan exactamente a su pregunta, ni se hace responsable de los comentarios o conclusiones añadidos por el agente de IA que está utilizando.
```

Write the filters by the names of the selected values (e.g. *Total Nacional*; *tamaño del hogar: 1, 2, 3, 4 y más*), never as `tv` codes such as `36:8688`. Do not put the period in the bullets: state it in the body of the answer.

* **Spanish:** this text, verbatim:

```text
Esta respuesta contiene datos oficiales del INE, puede comprobarlos en:
[FUENTES]
El INE no puede garantizar que estos datos respondan exactamente a su pregunta, ni se hace responsable de los comentarios o conclusiones añadidos por el agente de IA que está utilizando.
```

* **English:** this text, verbatim:

```text
This answer contains official INE data, which you can check at:
[SOURCES]
INE cannot guarantee that this data answers your question exactly, nor is it responsible for the comments or conclusions added by the AI agent you are using.
```

* **Any other language:** a faithful translation of the Spanish text, without adding, removing or softening anything.

If the operation or table name in `source` is `null` (this server instance did not list that table), use the names returned by Step 2 if you have them, or cite the table by its ID and URL; never invent a name.

If using multiple tables, list the source of each table/dataset separately in the final message. If no data is found (`no_data`) after trying relevant operations/tables, do not fabricate numbers; if still unresolved, state literally: `I cannot find the information in the INE API.`