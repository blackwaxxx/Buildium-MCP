"""Undo plans for every write in the spec, not only the ones thought of."""

from __future__ import annotations

import re

import pytest

from buildium_mcp import changes, paths
from buildium_mcp.changes import CannotUndo
from buildium_mcp.spec import load_index

INDEX = load_index(paths.packaged_spec_path())
WRITES = [ep for ep in INDEX.endpoints if ep.method != "get"]


def sample(schema, name="", depth=0, n=1):
    """A record of this shape. `n` tells two of them apart."""
    node = schema
    while isinstance(node, dict) and "$ref" in node:
        node = INDEX._deref(node["$ref"])
    properties, items, _open = INDEX.shape(schema)
    if items is not None:
        return [sample(items, name, depth + 1, n)] if depth < 6 else []
    if properties:
        if depth >= 6:
            return None
        return {k: sample(v, k, depth + 1, n) for k, v in properties.items()}
    for part in (node, *node.get("allOf", [])):
        while "$ref" in part:
            part = INDEX._deref(part["$ref"])
        if part.get("enum"):
            values = part["enum"]
            return "Home" if "Home" in values and "Cell" in values else values[-1]
        kind = part.get("type")
        if kind == "integer":
            return 100 + n
        if kind == "number":
            return 10.5 + n
        if kind == "boolean":
            return bool(n % 2)
        if kind == "string":
            return "2026-12-0%dT00:00:00Z" % n if part.get("format") == "date-time" else (
                "2026-12-0%d" % n if part.get("format") == "date" else f"{name} {n}")
    return None


def concrete(path):
    path = path.replace("{entityType}", "Rental")
    ids = iter(range(11, 99))
    return re.sub(r"\{[^}]+\}", lambda _m: str(next(ids)), path)


def kind_of(value):
    return ("list" if isinstance(value, list) else "dict" if isinstance(value, dict) else
            "bool" if isinstance(value, bool) else "number" if isinstance(value, (int, float))
            else "text" if isinstance(value, str) else "null")


def mismatches(schema, body, where=""):
    """Where `body` is not what the request takes."""
    properties, items, _open = INDEX.shape(schema)
    if items is not None:
        if not isinstance(body, list):
            return [f"{where}: {kind_of(body)}, not a list"]
        return [m for i, row in enumerate(body) for m in mismatches(items, row, f"{where}[{i}]")]
    if properties:
        if body is None:
            return []
        if not isinstance(body, dict):
            return [f"{where}: {kind_of(body)}, not an object"]
        return [m for k, v in body.items() for m in
                (mismatches(properties[k], v, f"{where}.{k}") if k in properties
                 else [f"{where}.{k}: unknown"])]
    expected = kind_of(sample(schema))
    if body is not None and expected != "null" and kind_of(body) != expected:
        return [f"{where}: {kind_of(body)}, not {expected}"]
    return []


def change_for(ep):
    path = concrete(ep.path)
    method = ep.method.upper()
    state = changes.state_path(INDEX, method, path)
    read = INDEX.resolve_path("GET", state) if state else None
    shown = INDEX.reply_schema(read[0]) if read else None
    change = {"id": "x", "method": method, "path": path, "query": {}, "result": "done",
              "body": sample(INDEX.body_schema(ep), n=2),
              "before": sample(shown, n=1) if read else None}
    if read:
        change |= {"state_path": state, "state_query": {}, "after": sample(shown, n=2)}
    return change


@pytest.mark.parametrize("ep", WRITES, ids=lambda ep: ep.key)
def test_every_undo_is_a_request_the_endpoint_takes(ep):
    change = change_for(ep)
    try:
        plan = changes.plan_undo(INDEX, change)
    except CannotUndo as exc:
        assert str(exc)
        return
    if plan.find_upload is not None:
        assert INDEX.resolve_path("DELETE", f"{plan.path}/1")
        return
    resolved = INDEX.resolve_path(plan.method, plan.path)
    assert resolved, f"{plan.method} {plan.path} does not exist"
    if plan.body is not None:
        assert mismatches(INDEX.body_schema(resolved[0]), plan.body) == []
