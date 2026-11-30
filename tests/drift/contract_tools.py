"""Load the files in contracts/ and check code artifacts against them.

Reusable from any test:

- ``ContractClient``: a TestClient that fails the test when any response under
  ``/delphisvision/api/v1`` diverges from ``openapi.yaml`` (path, method, status or body).
- ``response_errors``: the same check for one response.
- ``app_drift``: static check of a FastAPI app's declared routes and models.
- ``event_errors`` / ``classifier_errors``: validate an SSE envelope or a classifier answer.
- ``introspect`` / ``schema_diff``: compare a live Postgres database with ``schema.sql``.

Contracts are the truth. A non-empty error list means the code is wrong, unless the PR is a
labeled contract change, which updates these tests in the same PR.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg
import yaml
from fastapi import FastAPI
from httpx2 import Response
from jsonschema import Draft202012Validator, FormatChecker
from starlette.testclient import TestClient

REPO = Path(__file__).resolve().parents[2]
CONTRACTS = REPO / "contracts"
SEED = REPO / "seed"
API_PREFIX = "/delphisvision/api/v1"
HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")

Schema = dict[str, Any]


class ContractDriftError(AssertionError):
    """Code diverged from a contract."""


# jsonschema skips date-time unless an extra package is installed, so check it here (RFC 3339).
FORMATS = FormatChecker()
_RFC3339 = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})", re.ASCII
)


@FORMATS.checks("date-time", raises=ValueError)
def _is_date_time(value: object) -> bool:
    if not isinstance(value, str):
        return True  # "type" reports non-strings.
    return bool(_RFC3339.fullmatch(value)) and bool(datetime.fromisoformat(value.upper()))


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


@cache
def openapi() -> Schema:
    return yaml.safe_load((CONTRACTS / "openapi.yaml").read_text(encoding="utf-8"))


@cache
def events_schema() -> Schema:
    return json.loads((CONTRACTS / "events.schema.json").read_text(encoding="utf-8"))


@cache
def classifier_schema() -> Schema:
    return json.loads((CONTRACTS / "classifier.schema.json").read_text(encoding="utf-8"))


def schema_sql() -> str:
    return (CONTRACTS / "schema.sql").read_text(encoding="utf-8")


def golden_cases() -> Schema:
    return json.loads((SEED / "golden-cases.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# OpenAPI 3.0 -> JSON Schema 2020-12
# ---------------------------------------------------------------------------

_SCHEMA_MAPS = ("properties", "$defs", "schemas", "patternProperties")


def oas_to_jsonschema(node: object) -> object:
    """Rewrite OpenAPI 3.0 ``nullable`` into JSON Schema null types and enums."""
    if isinstance(node, list):
        return [oas_to_jsonschema(item) for item in node]
    if not isinstance(node, dict):
        return node
    out: Schema = {}
    for key, value in node.items():
        if key == "nullable":
            continue
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {name: oas_to_jsonschema(sub) for name, sub in value.items()}
        else:
            out[key] = oas_to_jsonschema(value)
    if node.get("nullable") is True:
        if isinstance(out.get("type"), str):
            out["type"] = [out["type"], "null"]
        if isinstance(out.get("enum"), list) and None not in out["enum"]:
            out["enum"] = [*out["enum"], None]
    return out


@cache
def _openapi_root() -> Schema:
    return {"components": oas_to_jsonschema(openapi()["components"])}


def openapi_validator(schema: Schema) -> Draft202012Validator:
    """Validator for one schema taken from openapi.yaml; local $refs resolve against it."""
    return Draft202012Validator(
        {**_openapi_root(), **oas_to_jsonschema(schema)}, format_checker=FORMATS
    )


def _messages(validator: Draft202012Validator, instance: object, where: str) -> list[str]:
    return [
        f"{where} at /{'/'.join(map(str, err.absolute_path))}: {err.message}"
        for err in sorted(validator.iter_errors(instance), key=lambda e: list(e.absolute_path))
    ]


# ---------------------------------------------------------------------------
# Responses (runtime)
# ---------------------------------------------------------------------------


@cache
def _path_patterns() -> list[tuple[re.Pattern[str], str]]:
    patterns = []
    for template in openapi()["paths"]:
        regex = re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(template))
        patterns.append((re.compile(regex), template))
    return patterns


def match_path(path: str) -> str | None:
    """Contract path template for a concrete request path, or None."""
    if path.startswith(API_PREFIX):
        path = path[len(API_PREFIX) :]
    for pattern, template in _path_patterns():
        if pattern.fullmatch(path):
            return template
    return None


def response_errors(
    method: str, path: str, status: int, content_type: str | None, body: bytes
) -> list[str]:
    """Everything about one response that openapi.yaml does not allow."""
    where = f"{method.upper()} {path} -> {status}"
    template = match_path(path)
    if template is None:
        return [f"{where}: path is not in contracts/openapi.yaml"]
    operation = openapi()["paths"][template].get(method.lower())
    if operation is None:
        return [f"{where}: method is not documented for {template}"]
    documented = operation["responses"].get(str(status))
    if documented is None:
        allowed = ", ".join(operation["responses"])
        return [f"{where}: status is not documented for {template} (allowed: {allowed})"]
    content = documented.get("content")
    if not content:
        return []  # The contract documents no body for this status.
    media = (content_type or "").split(";")[0].strip()
    if media not in content:
        return [f"{where}: content type {media or 'none'!r} is not one of {sorted(content)}"]
    if media != "application/json":
        return []
    try:
        instance = json.loads(body)
    except ValueError as exc:
        return [f"{where}: body is not JSON ({exc})"]
    return _messages(openapi_validator(content[media]["schema"]), instance, where)


def check_response(response: Response) -> None:
    """Raise ContractDriftError if a response under API_PREFIX diverges from openapi.yaml."""
    path = urlsplit(str(response.request.url)).path
    if not path.startswith(API_PREFIX):
        return
    errors = response_errors(
        response.request.method,
        path,
        response.status_code,
        response.headers.get("content-type"),
        response.content,
    )
    if errors:
        raise ContractDriftError("\n".join(errors))


class ContractClient(TestClient):
    """TestClient that checks every contract-route response against openapi.yaml."""

    def request(self, *args: object, **kwargs: object) -> Response:  # type: ignore[override]
        response = super().request(*args, **kwargs)
        check_response(response)
        return response


# ---------------------------------------------------------------------------
# Static app check: declared routes and models vs openapi.yaml
# ---------------------------------------------------------------------------


def _deref(schema: Schema, root: Schema) -> Schema:
    while "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            raise ValueError(f"only local $refs are supported, got {ref}")
        target: Any = root
        for part in ref[2:].split("/"):
            target = target[part]
        schema = {**target, **{k: v for k, v in schema.items() if k != "$ref"}}
    return schema


def canonical(schema: Schema, root: Schema) -> Schema:
    """Shape of a schema with naming, docs and union spelling stripped away.

    Keeps type, nullability, enum, properties, required and items. Formats, patterns and
    bounds are left to runtime validation (``response_errors``).
    """
    schema = _deref(schema, root)
    out: Schema = {"types": set(), "nullable": bool(schema.get("nullable")), "enum": None}
    parts = schema.get("allOf", [])
    options = schema.get("anyOf", []) or schema.get("oneOf", [])
    for option in options:
        sub = canonical(option, root)
        if sub["types"] == {"null"} or (not sub["types"] and sub["nullable"]):
            out["nullable"] = True
        else:
            parts = [*parts, option]
    raw_types = schema.get("type", [])
    for t in [raw_types] if isinstance(raw_types, str) else raw_types:
        if t == "null":
            out["nullable"] = True
        else:
            out["types"].add(t)
    values = schema.get("enum", [schema["const"]] if "const" in schema else None)
    if values is not None:
        out["nullable"] = out["nullable"] or None in values
        out["enum"] = {v for v in values if v is not None}
    if "properties" in schema:
        out["properties"] = {k: canonical(v, root) for k, v in schema["properties"].items()}
        out["required"] = set(schema.get("required", []))
    if "items" in schema:
        out["items"] = canonical(schema["items"], root)
    for part in parts:
        sub = canonical(part, root)
        out["types"] |= sub["types"]
        out["nullable"] = out["nullable"] or sub["nullable"]
        if sub["enum"] is not None:
            out["enum"] = sub["enum"] if out["enum"] is None else out["enum"] & sub["enum"]
        if "properties" in sub:
            out.setdefault("properties", {}).update(sub["properties"])
            out["required"] = out.get("required", set()) | sub["required"]
        if "items" in sub:
            out["items"] = sub["items"]
    return out


def _compatible_types(code: set[str], contract: set[str]) -> bool:
    if not contract or code == contract:
        return True
    widened = {"number" if t == "integer" else t for t in code}
    return code <= contract or widened <= contract


def shape_diff(where: str, code: Schema, contract: Schema, *, response: bool) -> list[str]:
    """Differences between two canonical shapes.

    For a response the code may promise less than the contract allows (narrower types, enums,
    no nulls) but must send every required field. For a request it is the reverse: the code
    must accept everything the contract allows and may require no more than the contract does.
    """
    errors: list[str] = []
    if response:
        out_types, in_types = code["types"], contract["types"]
    else:
        out_types, in_types = contract["types"], code["types"]
    if not _compatible_types(out_types, in_types):
        errors.append(f"{where}: type {sorted(code['types'])} vs {sorted(contract['types'])}")
    narrow, wide = (code, contract) if response else (contract, code)
    if narrow["nullable"] and not wide["nullable"]:
        errors.append(f"{where}: nullable in {'code' if response else 'contract'} only")
    if wide["enum"] is not None and (narrow["enum"] is None or not narrow["enum"] <= wide["enum"]):
        errors.append(f"{where}: enum {_fmt(code['enum'])} vs contract {_fmt(contract['enum'])}")
    if "properties" in contract or "properties" in code:
        code_props, contract_props = code.get("properties", {}), contract.get("properties", {})
        for name in sorted(contract_props.keys() - code_props.keys()):
            errors.append(f"{where}.{name}: in contract, missing in code")
        for name in sorted(code_props.keys() - contract_props.keys()):
            errors.append(f"{where}.{name}: in code, not in contract")
        code_req, contract_req = code.get("required", set()), contract.get("required", set())
        must_have, may_have = (contract_req, code_req) if response else (code_req, contract_req)
        for name in sorted(must_have - may_have):
            side = "code" if response else "contract"
            errors.append(f"{where}.{name}: required in one side only (optional in {side})")
        for name in sorted(code_props.keys() & contract_props.keys()):
            errors += shape_diff(
                f"{where}.{name}", code_props[name], contract_props[name], response=response
            )
    if "items" in contract and "items" in code:
        errors += shape_diff(f"{where}[]", code["items"], contract["items"], response=response)
    elif "items" in contract:
        errors.append(f"{where}: array items undeclared in code")
    return errors


def _fmt(values: Iterable[Any] | None) -> str:
    return "none" if values is None else str(sorted(values, key=str))


def _json_schema(entry: Schema | None) -> Schema | None:
    if not entry:
        return None
    return entry.get("content", {}).get("application/json", {}).get("schema")


def app_drift(app: FastAPI) -> list[str]:
    """Every way the app's declared contract routes diverge from openapi.yaml."""
    spec, contract = app.openapi(), openapi()
    errors: list[str] = []
    for path, item in spec.get("paths", {}).items():
        if not path.startswith(API_PREFIX):
            continue
        template = path[len(API_PREFIX) :] or "/"
        contract_item = contract["paths"].get(template)
        if contract_item is None:
            errors.append(f"{path}: route is not in contracts/openapi.yaml")
            continue
        for method in HTTP_METHODS:
            if method not in item:
                continue
            where = f"{method.upper()} {template}"
            op, contract_op = item[method], contract_item.get(method)
            if contract_op is None:
                errors.append(f"{where}: method is not in contracts/openapi.yaml")
                continue
            errors += _operation_drift(where, op, contract_op, spec, contract)
    return errors


def _operation_drift(
    where: str, op: Schema, contract_op: Schema, spec: Schema, contract: Schema
) -> list[str]:
    errors: list[str] = []
    contract_body = _json_schema(contract_op.get("requestBody"))
    code_body = _json_schema(op.get("requestBody"))
    if contract_body is not None and code_body is not None:
        errors += shape_diff(
            f"{where} request",
            canonical(code_body, spec),
            canonical(contract_body, contract),
            response=False,
        )
    elif contract_body is not None and "requestBody" in contract_op:
        if "application/json" in contract_op["requestBody"].get("content", {}):
            errors.append(f"{where}: contract has a JSON request body, code declares none")
    for status, response in op.get("responses", {}).items():
        documented = contract_op["responses"].get(status)
        if documented is None:
            if status == "422":
                continue  # FastAPI documents its automatic validation error on every route.
            errors.append(f"{where}: status {status} is not in contracts/openapi.yaml")
            continue
        code_schema, contract_schema = _json_schema(response), _json_schema(documented)
        label = f"{where} {status}"
        if contract_schema is None:
            if code_schema:
                errors.append(f"{label}: code declares a JSON body, contract has none")
        elif not code_schema:
            errors.append(f"{label}: no response model declared (contract has a schema)")
        else:
            errors += shape_diff(
                label,
                canonical(code_schema, spec),
                canonical(contract_schema, contract),
                response=True,
            )
    return errors


# ---------------------------------------------------------------------------
# Events and classifier output
# ---------------------------------------------------------------------------


@cache
def _events_validator() -> Draft202012Validator:
    return Draft202012Validator(events_schema(), format_checker=FORMATS)


@cache
def _classifier_validator() -> Draft202012Validator:
    return Draft202012Validator(classifier_schema(), format_checker=FORMATS)


def event_errors(envelope: object) -> list[str]:
    """Everything about one SSE envelope that events.schema.json does not allow."""
    kind = envelope.get("type") if isinstance(envelope, dict) else None
    return _messages(_events_validator(), envelope, f"event {kind}")


def classifier_errors(output: object) -> list[str]:
    """Everything about one classifier answer that classifier.schema.json does not allow."""
    return _messages(_classifier_validator(), output, "classifier output")


# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------

# Bookkeeping tables that migration tooling adds on top of the contract.
TOOLING_TABLES = frozenset({"schema_migrations"})


def introspect(conn: psycopg.Connection) -> Schema:
    """Structural snapshot of the public schema: columns, enums, constraints, indexes, views,
    functions. Constraint and index names are dropped so equivalent DDL compares equal."""

    def rows(sql: str) -> list[tuple[Any, ...]]:
        return list(conn.execute(sql).fetchall())

    columns: dict[str, dict[str, tuple[str, bool, str | None]]] = {}
    # format_type keeps modifiers, so numeric(10,6) and numeric(10,2) differ.
    for table, column, kind, nullable, default in rows(
        "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod), NOT a.attnotnull,"
        " pg_get_expr(d.adbin, d.adrelid) FROM pg_attribute a"
        " JOIN pg_class c ON c.oid = a.attrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum"
        " WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')"
        " AND a.attnum > 0 AND NOT a.attisdropped ORDER BY c.relname, a.attnum"
    ):
        columns.setdefault(table, {})[column] = (kind, nullable, default)
    enums: dict[str, list[str]] = {}
    for name, label in rows(
        "SELECT t.typname, e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid"
        " JOIN pg_namespace n ON n.oid = t.typnamespace WHERE n.nspname = 'public'"
        " ORDER BY t.typname, e.enumsortorder"
    ):
        enums.setdefault(name, []).append(label)
    constraints: dict[str, set[str]] = {}
    for table, definition in rows(
        "SELECT c.conrelid::regclass::text, pg_get_constraintdef(c.oid) FROM pg_constraint c"
        " JOIN pg_namespace n ON n.oid = c.connamespace"
        " WHERE n.nspname = 'public' AND c.conrelid <> 0"
    ):
        constraints.setdefault(table, set()).add(definition)
    indexes: dict[str, set[str]] = {}
    for table, name, definition in rows(
        "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
    ):
        unnamed = definition.replace(f"INDEX {name} ON", "INDEX ON", 1)
        indexes.setdefault(table, set()).add(unnamed)
    views = dict(rows("SELECT viewname, definition FROM pg_views WHERE schemaname = 'public'"))
    functions = dict(
        rows(
            "SELECT p.proname, pg_get_functiondef(p.oid) FROM pg_proc p"
            " JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'"
        )
    )
    return {
        "columns": columns,
        "enums": enums,
        "constraints": constraints,
        "indexes": indexes,
        "views": views,
        "functions": functions,
    }


def schema_diff(
    contract: Schema, code: Schema, ignore: Iterable[str] = TOOLING_TABLES
) -> list[str]:
    """Every difference between the contract database and the one the code built."""
    ignored = set(ignore)
    errors: list[str] = []
    for category in ("columns", "enums", "constraints", "indexes", "views", "functions"):
        want = {k: v for k, v in contract[category].items() if k not in ignored}
        have = {k: v for k, v in code[category].items() if k not in ignored}
        for name in sorted(want.keys() - have.keys()):
            errors.append(f"{category} {name}: in schema.sql, missing in code")
        for name in sorted(have.keys() - want.keys()):
            errors.append(f"{category} {name}: in code, not in schema.sql")
        for name in sorted(want.keys() & have.keys()):
            errors += _entry_diff(f"{category} {name}", want[name], have[name])
    return errors


def _entry_diff(where: str, want: object, have: object) -> list[str]:
    if want == have:
        return []
    if isinstance(want, dict) and isinstance(have, dict):
        errors = [f"{where}.{k}: in schema.sql, missing in code" for k in want.keys() - have]
        errors += [f"{where}.{k}: in code, not in schema.sql" for k in have.keys() - want]
        errors += [
            f"{where}.{k}: schema.sql {want[k]} vs code {have[k]}"
            for k in want.keys() & have.keys()
            if want[k] != have[k]
        ]
        return sorted(errors)
    if isinstance(want, set) and isinstance(have, set):
        return [f"{where}: in schema.sql only: {d}" for d in sorted(want - have)] + [
            f"{where}: in code only: {d}" for d in sorted(have - want)
        ]
    return [f"{where}: schema.sql {want!r} vs code {have!r}"]


def check_values(snapshot: Schema, table: str, column: str) -> set[str] | None:
    """Allowed values of a column: its enum labels, or the list in a CHECK (col IN (...))."""
    kind = snapshot["columns"][table][column][0]
    if kind in snapshot["enums"]:
        return set(snapshot["enums"][kind])
    for definition in snapshot["constraints"].get(table, ()):
        match = re.fullmatch(rf"CHECK \(\({column} = ANY \(ARRAY\[(.*)\]\)\)\)", definition)
        if match:
            return set(re.findall(r"'([^']*)'::text", match.group(1)))
    return None
